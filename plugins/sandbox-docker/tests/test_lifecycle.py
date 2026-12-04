"""Session lifecycle against the in-memory engine fake: create, image and
network provisioning, teardown/reap volume behaviour, and orphan recovery."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from aiodocker.exceptions import DockerError  # pyright: ignore[reportMissingImports]
from pydantic import SecretStr
from tai42_contract.sandbox import (
    PreparedEnvironment,
    SandboxError,
    SandboxSessionSpec,
    SandboxSpecRejectedError,
    SandboxVerbNotSupportedError,
)
from tai42_kit.sandbox import (
    LABEL_DURABILITY,
    LABEL_SANDBOX,
    LABEL_WORKSPACE,
    permissive_policy,
)
from tai42_kit.sandbox.conformance_harness import held_runtime, moved_clock

from tai42_sandbox_docker.provider import (
    INTERNAL_NETWORK,
    DockerSandbox,
    volume_name,
)
from tai42_sandbox_docker.settings import DockerSandboxSettings

from .conftest import FakeContainer, FakeDocker, FakeVolume


def _settings(**overrides: Any) -> DockerSandboxSettings:
    base: dict[str, Any] = {"host": "tcp://engine:2376"}
    base.update(overrides)
    return DockerSandboxSettings(**base)


def _sandbox(fake_docker: FakeDocker, **settings_overrides) -> DockerSandbox:
    sandbox = DockerSandbox(
        docker=fake_docker, attach=fake_docker.attach_exec, settings=_settings(**settings_overrides)
    )
    sandbox.bind_policy(permissive_policy())
    return sandbox


def _container_of(fake_docker: FakeDocker, session: Any) -> FakeContainer:
    [container] = [c for c in fake_docker.store_containers if c.id == held_runtime(session).id]
    return container


def _spec(**overrides) -> SandboxSessionSpec:
    base = {
        "image": "img:1",
        "workspace_key": "ws1",
        "durability": "ephemeral",
        "network": "egress",
        "ttl_seconds": 300,
    }
    base.update(overrides)
    return SandboxSessionSpec(**base)


async def test_create_ephemeral_session(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    sandbox = _sandbox(fake_docker)
    session = await sandbox.create_session(_spec(workspace_key="wsE"))

    assert session.workspace_path == "/workspace"
    assert len(fake_docker.store_containers) == 1
    container = fake_docker.store_containers[0]
    assert container.name is None  # no tai-sbx-* name for an ephemeral session
    assert container.running


async def test_spec_env_reaches_each_exec_of_the_session_and_not_the_container_config(
    fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_docker.seed_image("img:1")
    sandbox = _sandbox(fake_docker)
    session = await sandbox.create_session(_spec(workspace_key="wsV", env={"TOKEN": SecretStr("s3cr3t")}))
    container = _container_of(fake_docker, session)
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
    sandbox = _sandbox(fake_docker, pull_policy="missing")
    await sandbox.create_session(_spec(workspace_key="wsP"))
    assert fake_docker.pulled == ["img:1"]


async def test_missing_image_under_never_policy_raises(fake_docker: FakeDocker) -> None:
    sandbox = _sandbox(fake_docker, pull_policy="never")
    with pytest.raises(SandboxError, match="airgapped"):
        await sandbox.create_session(_spec(workspace_key="wsN"))
    assert fake_docker.pulled == []


async def test_internal_network_is_provisioned(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    sandbox = _sandbox(fake_docker)
    await sandbox.create_session(_spec(workspace_key="wsI", network="internal"))
    assert INTERNAL_NETWORK in fake_docker.store_networks
    created = fake_docker.network_configs[0]
    assert created["Internal"] is True


async def test_persistent_session_creates_its_own_container_and_the_named_volume(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    sandbox = _sandbox(fake_docker)
    session = await sandbox.create_session(_spec(workspace_key="wsK", durability="persistent"))

    [container] = fake_docker.store_containers
    assert container.id == held_runtime(session).id
    assert container.running
    assert volume_name("wsK") in fake_docker.store_volumes


async def test_a_persistent_create_over_a_container_an_earlier_create_left_standing_makes_its_own(
    fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_docker.seed_image("img:1")
    fake_docker.seed_image("img:2")
    sandbox = _sandbox(fake_docker)
    started = FakeContainer.start

    async def _start_reply_lost(container: FakeContainer) -> None:
        raise DockerError(500, f"start {container.id}: the reply was lost")

    monkeypatch.setattr(FakeContainer, "start", _start_reply_lost)
    with pytest.raises(SandboxError):
        await sandbox.create_session(_spec(workspace_key="wsA", durability="persistent"))
    [leftover] = fake_docker.store_containers
    monkeypatch.setattr(FakeContainer, "start", started)

    session = await sandbox.create_session(_spec(workspace_key="wsA", durability="persistent", image="img:2"))

    own = held_runtime(session).id
    assert own != leftover.id
    [made] = [container for container in fake_docker.store_containers if container.id == own]
    assert made.running
    assert made.config["Image"] == "img:2"
    assert not leftover.running
    await sandbox.recover_orphans()
    assert leftover.deleted
    assert not made.deleted


async def test_persistent_volume_rejected_when_engine_cannot_create(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    fake_docker.volume_create_fails = True
    sandbox = _sandbox(fake_docker)
    with pytest.raises(SandboxSpecRejectedError, match="persistent"):
        await sandbox.create_session(_spec(workspace_key="wsV", durability="persistent"))


async def test_reap_keeps_persistent_volume(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    sandbox = _sandbox(fake_docker)
    session = await sandbox.create_session(_spec(workspace_key="wsR", durability="persistent"))

    expires_at = (await session.info()).expires_at
    assert expires_at is not None
    with moved_clock(sandbox, expires_at + timedelta(seconds=1)):
        reaped = await sandbox.reap()

    assert session.id in reaped
    container = fake_docker.store_containers[0]
    assert container.deleted
    # The durable volume survives the reap.
    assert not fake_docker.store_volumes[volume_name("wsR")].deleted


async def test_destroy_removes_persistent_volume_unforced(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    sandbox = _sandbox(fake_docker)
    session = await sandbox.create_session(_spec(workspace_key="wsD", durability="persistent"))

    await sandbox.destroy_session(session.id)

    volume = fake_docker.store_volumes[volume_name("wsD")]
    assert volume.deleted
    assert volume.delete_forced is False  # never forced


async def test_destroy_surfaces_volume_in_use(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    sandbox = _sandbox(fake_docker)
    session = await sandbox.create_session(_spec(workspace_key="wsU", durability="persistent"))
    fake_docker.store_volumes[volume_name("wsU")].in_use = True

    with pytest.raises(SandboxError, match="in use"):
        await sandbox.destroy_session(session.id)
    # The referencing worker's volume is left in place, never force-removed.
    assert not fake_docker.store_volumes[volume_name("wsU")].deleted


async def test_destroy_is_idempotent_on_missing_container(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    sandbox = _sandbox(fake_docker)
    session = await sandbox.create_session(_spec(workspace_key="wsG"))
    fake_docker.store_containers[0].delete_error = 404  # externally removed

    # A NotFound on the container is swallowed to a no-op on the explicit teardown.
    await sandbox.destroy_session(session.id)


async def test_the_keep_disks_destroy_of_a_gone_container_is_a_no_op(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    sandbox = _sandbox(fake_docker)
    session = await sandbox.create_session(_spec())
    fake_docker.store_containers[0].delete_error = 404

    await session.destroy(remove_workspace=False)

    assert await sandbox.session_ledger.read_row(session.id) is None


async def test_recover_orphans_destroys_each_rowless_container_keeping_the_persistent_volume(
    fake_docker: FakeDocker,
) -> None:
    ephemeral = FakeContainer(
        container_id="orphan-eph",
        name="tai-sbx-old-eph",
        config={"Labels": {LABEL_SANDBOX: "1", LABEL_DURABILITY: "ephemeral", LABEL_WORKSPACE: "old-eph"}},
    )
    persistent = FakeContainer(
        container_id="orphan-per",
        name="tai-sbx-old-per",
        config={"Labels": {LABEL_SANDBOX: "1", LABEL_DURABILITY: "persistent", LABEL_WORKSPACE: "old-per"}},
    )
    fake_docker.store_containers.extend([ephemeral, persistent])
    fake_docker.store_volumes[volume_name("old-per")] = FakeVolume(volume_name("old-per"))

    sandbox = _sandbox(fake_docker)
    handled = await sandbox.recover_orphans()

    assert ephemeral.deleted
    assert persistent.deleted
    assert not fake_docker.store_volumes[volume_name("old-per")].deleted
    assert sorted(handled) == [
        "destroyed the object orphan-eph with no row on workspace old-eph, disks kept",
        "destroyed the object orphan-per with no row on workspace old-per, disks kept",
    ]


@pytest.mark.parametrize(
    "verb",
    ["sleep_session", "remove_workspace", "list_dir", "put_file(directory=True)", "prepare_environment"],
)
async def test_each_verb_this_provider_lacks_is_refused_naming_it_with_the_key_as_before(
    fake_docker: FakeDocker, verb: str
) -> None:
    fake_docker.seed_image("img:1")
    sandbox = _sandbox(fake_docker)
    session = await sandbox.create_session(_spec(workspace_key="refusing", durability="persistent"))
    try:
        calls = {
            "sleep_session": lambda: sandbox.sleep_session(session.id),
            "remove_workspace": lambda: sandbox.remove_workspace("rowless-key"),
            "list_dir": lambda: session.list_dir("."),
            # A tar of no entry: its two end-of-archive blocks.
            "put_file(directory=True)": lambda: session.put_file(".", bytes(1024), directory=True),
            "prepare_environment": lambda: sandbox.prepare_environment(
                PreparedEnvironment(image="img:1", home_path="/home/user")
            ),
        }
        with pytest.raises(SandboxVerbNotSupportedError, match=r"not supported by DockerSandbox$") as refused:
            await calls[verb]()
        assert refused.value.verb == verb
        info = await session.info()
        assert info.state == "running"
        row, hold = await sandbox.session_ledger.read_key("rowless-key")
        assert (row, hold) == (None, None)
        assert _container_of(fake_docker, session).running
        await session.exec(["true"], timeout_seconds=30)
    finally:
        await session.destroy()


async def test_a_destroy_removing_the_workspace_from_a_worker_not_holding_the_session_is_refused_with_nothing_ended(
    fake_docker: FakeDocker,
) -> None:
    fake_docker.seed_image("img:1")
    sandbox = _sandbox(fake_docker)
    session = await sandbox.create_session(_spec(workspace_key="unheld-destroy", durability="persistent"))
    container = _container_of(fake_docker, session)
    peer = _sandbox(fake_docker)

    with pytest.raises(SandboxVerbNotSupportedError, match=r"^remove_workspace: not supported by DockerSandbox$"):
        await peer.destroy_session(session.id)

    assert not container.deleted
    assert container in fake_docker.store_containers
    row = await sandbox.session_ledger.read_row(session.id)
    assert row is not None
    assert row.state == "running"

    await peer.destroy_session(session.id, remove_workspace=False)

    assert container.deleted
    assert await sandbox.session_ledger.read_row(session.id) is None
    assert not fake_docker.store_volumes[volume_name("unheld-destroy")].deleted
