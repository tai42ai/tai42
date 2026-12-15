"""Session lifecycle against the in-memory engine fake: create, image and
network provisioning, teardown/reap volume behaviour, and orphan recovery."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import aiohttp
import pytest
from aiodocker.exceptions import DockerError  # pyright: ignore[reportMissingImports]
from pydantic import SecretStr
from tai42_contract.sandbox import (
    SESSION_MARKER_NAME,
    PreparedEnvironment,
    ProviderCapabilities,
    SandboxError,
    SandboxSpecRejectedError,
    SandboxVerbNotSupportedError,
)
from tai42_kit.sandbox import (
    MARKER_DURABILITY,
    MARKER_NETWORK,
    MARKER_ROW,
    MARKER_SANDBOX,
    MARKER_WAY_HOSTS,
    MARKER_WORKSPACE,
)
from tai42_kit.sandbox.conformance_harness import EMPTY_TAR, moved_clock, no_claim_to_lose, runtime_of

from tai42_sandbox_docker.container_config import (
    INTERNAL_NETWORK,
    home_volume_name,
    volume_name,
)

from .conftest import FakeContainer, FakeDocker, FakeVolume, docker_sandbox, session_spec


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
    assert container.name is None  # no tai-sbx-* name for an ephemeral session
    assert container.running


async def test_spec_env_reaches_each_exec_of_the_session_and_not_the_container_config(
    fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    session = await sandbox.create_session(session_spec(workspace_key="wsV", env={"TOKEN": SecretStr("s3cr3t")}))
    container = await _container_of(fake_docker, session)
    assert "Env" not in container.config
    created = container.exec
    environments: list[dict[str, str]] = []

    async def recorded(**kwargs: Any) -> Any:
        environments.append(kwargs["environment"])
        return await created(**kwargs)

    monkeypatch.setattr(container, "exec", recorded)
    await session.exec(["true"], timeout_seconds=5)
    assert environments == [{"TOKEN": "s3cr3t"}]


async def test_missing_image_is_pulled_under_missing_policy(fake_docker: FakeDocker) -> None:
    sandbox = docker_sandbox(fake_docker, pull_policy="missing")
    await sandbox.create_session(session_spec(workspace_key="wsP"))
    assert fake_docker.pulled == ["img:1"]


async def test_missing_image_under_never_policy_raises(fake_docker: FakeDocker) -> None:
    sandbox = docker_sandbox(fake_docker, pull_policy="never")
    with pytest.raises(SandboxError, match="airgapped"):
        await sandbox.create_session(session_spec(workspace_key="wsN"))
    assert fake_docker.pulled == []


async def test_internal_network_is_provisioned(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    await sandbox.create_session(session_spec(workspace_key="wsI", network="internal"))
    assert INTERNAL_NETWORK in fake_docker.store_networks
    created = fake_docker.network_configs[0]
    assert created["Internal"] is True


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
    assert set(fake_docker.store_volumes) == {volume_name("wsK"), home_volume_name("wsK")}
    for volume in fake_docker.store_volumes.values():
        assert volume.labels == {MARKER_SANDBOX: "1", MARKER_WORKSPACE: "wsK", MARKER_DURABILITY: "persistent"}
        assert volume.files == {SESSION_MARKER_NAME: "wsK"}


async def test_the_container_carries_the_markers_of_its_session_beside_the_spec_s_labels(
    fake_docker: FakeDocker,
) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    session = await sandbox.create_session(session_spec(workspace_key="wsM", labels={"team": "relay"}))

    container = await _container_of(fake_docker, session)
    assert container.config["Labels"] == {
        "team": "relay",
        MARKER_SANDBOX: "1",
        MARKER_WORKSPACE: "wsM",
        MARKER_ROW: session.id,
        MARKER_DURABILITY: "ephemeral",
        MARKER_NETWORK: "egress",
    }


async def test_the_container_carries_the_way_host_addresses_it_was_given(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    session = await sandbox.create_session(session_spec())
    row = await sandbox.read_session(session.id)

    ref = await sandbox._create_compute(row, session_spec(), ("192.0.2.1", "192.0.2.2"), no_claim_to_lose)

    made = fake_docker.store_containers[-1]
    assert ref == {"container": made.id}
    assert made.config["Labels"][MARKER_WAY_HOSTS] == "192.0.2.1,192.0.2.2"


async def test_a_create_makes_its_own_container_beside_one_left_standing_on_its_key(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    leftover = FakeContainer(
        container_id="leftover",
        name=None,
        config={"Labels": {MARKER_SANDBOX: "1", MARKER_WORKSPACE: "wsA", MARKER_DURABILITY: "persistent"}},
    )
    fake_docker.store_containers.append(leftover)
    sandbox = docker_sandbox(fake_docker)

    session = await sandbox.create_session(session_spec(workspace_key="wsA", durability="persistent"))

    made = await _container_of(fake_docker, session)
    assert made is not leftover
    assert made.running
    assert not leftover.running


async def test_a_create_whose_compute_fails_keeps_the_disks_it_made(
    fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_docker.seed_image("img:1")

    async def _start_fails(container: FakeContainer) -> None:
        raise DockerError(500, f"start {container.id}: failed")

    monkeypatch.setattr(FakeContainer, "start", _start_fails)
    with pytest.raises(SandboxError, match="docker engine error"):
        await docker_sandbox(fake_docker).create_session(session_spec(workspace_key="wsF", durability="persistent"))

    assert set(fake_docker.store_volumes) == {volume_name("wsF"), home_volume_name("wsF")}
    assert not any(volume.deleted for volume in fake_docker.store_volumes.values())


async def test_persistent_volume_rejected_when_engine_cannot_create(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    fake_docker.volume_create_failures = {volume_name("wsV")}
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
    with pytest.raises(SandboxSpecRejectedError, match=r"'tai-sbx-wsH\.home'"):
        await sandbox.create_session(session_spec(workspace_key="wsH", durability="persistent"))
    assert fake_docker.store_volumes[volume_name("wsH")].deleted


async def test_a_failed_home_volume_leaves_a_workspace_volume_that_stood_before(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    stood = FakeVolume(volume_name("wsS"))
    fake_docker.store_volumes[stood.name] = stood
    fake_docker.volume_create_failures = {home_volume_name("wsS")}
    with pytest.raises(SandboxSpecRejectedError):
        await docker_sandbox(fake_docker).create_session(session_spec(workspace_key="wsS", durability="persistent"))
    assert not stood.deleted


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
    assert fake_docker.store_volumes[volume_name("wsC")].deleted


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
        (volume_name("wsL"), True)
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


async def test_a_vm_isolation_floor_is_refused_before_anything_is_made(fake_docker: FakeDocker) -> None:
    sandbox = docker_sandbox(fake_docker)
    with pytest.raises(SandboxSpecRejectedError, match="vm"):
        await sandbox.create_session(session_spec(isolation="vm"))
    assert fake_docker.store_containers == []


async def test_the_capabilities_are_what_a_create_is_honoured_for(fake_docker: FakeDocker) -> None:
    assert await docker_sandbox(fake_docker).capabilities() == ProviderCapabilities(
        tiers=frozenset({"none", "internal", "egress"}),
        isolation=frozenset({"none", "container"}),
        caps=True,
        create_env=True,
    )


async def test_a_worker_that_did_not_create_the_session_runs_its_execs(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    session = await docker_sandbox(fake_docker).create_session(session_spec(workspace_key="wsP"))

    reached = await docker_sandbox(fake_docker).get_session(session.id)

    assert (await reached.exec(["true"], timeout_seconds=5)).exit_code == 0
    runtime = await runtime_of(reached)
    assert (runtime.id, runtime.home_path) == (fake_docker.store_containers[0].id, "/home/user")


async def test_an_exec_on_a_worker_without_the_session_s_env_is_refused_and_never_runs(
    fake_docker: FakeDocker,
) -> None:
    fake_docker.seed_image("img:1")
    session = await docker_sandbox(fake_docker).create_session(session_spec(env={"TOKEN": SecretStr("s3cr3t")}))
    reached = await docker_sandbox(fake_docker).get_session(session.id)

    with pytest.raises(SandboxError, match="create-time env is held only by the worker that created it"):
        await reached.exec(["true"], timeout_seconds=5)

    assert fake_docker.store_containers[0].execs == []
    await reached.put_file("note.txt", b"bytes")
    assert await reached.get_file("note.txt") == b"bytes"


async def test_the_env_of_a_session_is_dropped_with_its_container(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    env = {"TOKEN": SecretStr("s3cr3t")}
    ended_here = await sandbox.create_session(session_spec(workspace_key="ws1", env=env))
    ended_elsewhere = await sandbox.create_session(session_spec(workspace_key="ws2", env=env))
    standing = await sandbox.create_session(session_spec(workspace_key="ws3", env=env))
    ids = [(await runtime_of(session)).id for session in (ended_here, ended_elsewhere, standing)]
    assert list(sandbox._create_envs) == ids

    await sandbox._destroy_compute({"container": ids[0]})
    assert list(sandbox._create_envs) == ids[1:]
    await docker_sandbox(fake_docker)._destroy_compute({"container": ids[1]})
    await sandbox._list_objects()
    assert list(sandbox._create_envs) == ids[2:]


async def test_a_listing_keeps_the_env_of_a_session_created_while_its_list_call_is_out(
    fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    engine_list = fake_docker.containers.list
    created: list[Any] = []

    async def _a_create_lands_after_the_engine_answered(**kwargs: Any) -> list[FakeContainer]:
        answer = await engine_list(**kwargs)
        created.append(await sandbox.create_session(session_spec(env={"TOKEN": SecretStr("s3cr3t")})))
        return answer

    monkeypatch.setattr(fake_docker.containers, "list", _a_create_lands_after_the_engine_answered)
    assert await sandbox._list_objects() == []
    monkeypatch.setattr(fake_docker.containers, "list", engine_list)

    ran = await created[0].exec(["printenv", "TOKEN"], timeout_seconds=5)
    assert ran.exit_code == 0


async def test_the_disks_of_a_key_are_removed_unforced_and_once(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    await sandbox._ensure_disks("wsR", session_spec(workspace_key="wsR", durability="persistent"))
    volumes = list(fake_docker.store_volumes.values())

    await sandbox._remove_disks("wsR")
    await sandbox._remove_disks("wsR")

    assert [(volume.deleted, volume.delete_forced) for volume in volumes] == [(True, False), (True, False)]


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

    for name in (volume_name("wsD"), home_volume_name("wsD")):
        volume = fake_docker.store_volumes[name]
        assert volume.deleted
        assert volume.delete_forced is False  # never forced


async def test_destroy_surfaces_volume_in_use(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    session = await sandbox.create_session(session_spec(workspace_key="wsU", durability="persistent"))
    fake_docker.store_volumes[volume_name("wsU")].in_use = True

    with pytest.raises(SandboxError, match="in use"):
        await sandbox.destroy_session(session.id)
    # The referencing worker's volume is left in place, never force-removed.
    assert not fake_docker.store_volumes[volume_name("wsU")].deleted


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
        config={"Labels": {MARKER_SANDBOX: "1", MARKER_DURABILITY: "ephemeral", MARKER_WORKSPACE: "old-eph"}},
    )
    persistent = FakeContainer(
        container_id="orphan-per",
        name="tai-sbx-old-per",
        config={"Labels": {MARKER_SANDBOX: "1", MARKER_DURABILITY: "persistent", MARKER_WORKSPACE: "old-per"}},
    )
    fake_docker.store_containers.extend([ephemeral, persistent])
    fake_docker.store_volumes[volume_name("old-per")] = FakeVolume(volume_name("old-per"))

    sandbox = docker_sandbox(fake_docker)
    handled = await sandbox.recover_orphans()

    assert ephemeral.deleted
    assert persistent.deleted
    assert not fake_docker.store_volumes[volume_name("old-per")].deleted
    assert len(handled) == 2


@pytest.mark.parametrize("verb", ["list_dir", "put_file(directory=True)", "prepare_environment"])
async def test_each_verb_this_provider_lacks_is_refused_naming_it_with_the_key_as_before(
    fake_docker: FakeDocker, verb: str
) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    session = await sandbox.create_session(session_spec(workspace_key="refusing", durability="persistent"))
    calls = {
        "list_dir": lambda: session.list_dir("."),
        "put_file(directory=True)": lambda: session.put_file(".", EMPTY_TAR, directory=True),
        "prepare_environment": lambda: sandbox.prepare_environment(
            PreparedEnvironment(image="img:1", home_path="/home/user")
        ),
    }
    with pytest.raises(SandboxVerbNotSupportedError, match=r"not supported by DockerSandbox$") as refused:
        await calls[verb]()
    assert refused.value.verb == verb
    assert (await session.info()).state == "running"
    assert (await _container_of(fake_docker, session)).running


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
