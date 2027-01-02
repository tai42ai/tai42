"""Engine construction, connection loudness, and the idempotent/race edge paths."""

from __future__ import annotations

import asyncio
import gc
import logging
import re
import ssl
import weakref
from datetime import timedelta
from pathlib import Path
from typing import Any

import aiohttp
import pytest
import trustme
from aiodocker.exceptions import DockerError
from tai42_contract.sandbox import (
    SandboxActsFailedError,
    SandboxError,
    SandboxFileNotFoundError,
    SandboxNetwork,
)
from tai42_kit.backend import PrivateLoop
from tai42_kit.clients.base import advance_client_epoch
from tai42_kit.loop_bound import close_retired_registries, release_loop_bound_resources
from tai42_kit.sandbox import (
    MARKER_DURABILITY,
    MARKER_NETWORK,
    MARKER_ROW,
    MARKER_SANDBOX,
    MARKER_WORKSPACE,
    ListedCompute,
)
from tai42_kit.sandbox.conformance_harness import moved_clock, runtime_of

from tai42_sandbox_docker import engine_connection
from tai42_sandbox_docker.container_config import home_volume_name, workspace_volume_name
from tai42_sandbox_docker.provider import DockerSandbox
from tai42_sandbox_docker.tier_networks import build_network_config

from .conftest import (
    FakeContainer,
    FakeDocker,
    FakeVolume,
    container_session,
    docker_sandbox,
    docker_settings,
    session_spec,
)

# -- engine construction ---------------------------------------------------------


async def test_engine_returns_injected_client_cached() -> None:
    client = object()
    sandbox = DockerSandbox(docker=client, settings=docker_settings())
    assert await sandbox._engine.client() is client
    assert await sandbox._engine.client() is client  # cached


async def test_the_client_the_engine_builds_is_the_one_every_later_call_gets() -> None:
    sandbox = DockerSandbox(settings=docker_settings(host="unix:///var/run/docker.sock"))
    client = await sandbox._engine.client()
    try:
        assert await sandbox._engine.client() is client
    finally:
        await release_loop_bound_resources()


def test_each_event_loop_gets_an_engine_client_of_its_own() -> None:
    # A client's session is bound to the loop it first ran on; another loop's calls through it fail.
    sandbox = DockerSandbox(settings=docker_settings(host="unix:///var/run/docker.sock"))

    async def take_client() -> object:
        client = await sandbox._engine.client()
        assert await sandbox._engine.client() is client
        await release_loop_bound_resources()
        return client

    assert asyncio.run(take_client()) is not asyncio.run(take_client())


async def test_the_loop_s_release_closes_its_client_and_connector_and_the_next_call_builds_another() -> None:
    sandbox = DockerSandbox(settings=docker_settings(host="unix:///var/run/docker.sock"))
    client = await sandbox._engine.client()
    await release_loop_bound_resources()
    assert client.session.closed
    assert client.connector.closed
    assert await sandbox._engine.client() is not client
    await release_loop_bound_resources()


def test_an_ended_job_loop_s_client_is_closed_and_the_loop_is_let_go() -> None:
    sandbox = DockerSandbox(settings=docker_settings(host="unix:///var/run/docker.sock"))
    job_loop = PrivateLoop()
    client = job_loop.run(sandbox._engine.client())
    ended = weakref.ref(job_loop.loop)
    job_loop.close()
    assert client.session.closed
    assert client.connector.closed
    del job_loop, client
    gc.collect()
    assert ended() is None


async def test_a_dropped_sandbox_s_client_is_closed_by_the_loop_s_release() -> None:
    reported: list[str] = []
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(lambda _loop, context: reported.append(context["message"]))
    try:
        sandbox = DockerSandbox(settings=docker_settings(host="unix:///var/run/docker.sock"))
        client = await sandbox._engine.client()
        dropped = weakref.ref(sandbox)
        del sandbox
        gc.collect()
        assert dropped() is None
        await release_loop_bound_resources()
        assert client.session.closed
        assert client.connector.closed
        del client
        gc.collect()
        assert reported == []
    finally:
        loop.set_exception_handler(None)


async def test_sandboxes_of_equal_settings_on_one_loop_share_one_client() -> None:
    first = DockerSandbox(settings=docker_settings(host="unix:///var/run/docker.sock"))
    second = DockerSandbox(settings=docker_settings(host="unix:///var/run/docker.sock"))
    try:
        assert await first._engine.client() is await second._engine.client()
    finally:
        await release_loop_bound_resources()


@pytest.mark.parametrize(
    ("host", "other_host"),
    [("unix:///var/run/docker.sock", "unix:///run/other.sock"), ("tcp://engine:2375", "tcp://other:2375")],
)
async def test_sandboxes_of_another_host_get_their_own_clients_and_the_release_closes_both(
    host: str, other_host: str
) -> None:
    first = await DockerSandbox(settings=docker_settings(host=host, tls_verify=False))._engine.client()
    other = await DockerSandbox(settings=docker_settings(host=other_host, tls_verify=False))._engine.client()
    assert other is not first
    await release_loop_bound_resources()
    assert first.connector.closed
    assert other.connector.closed


def _write_client_identity(directory: Path) -> dict[str, str]:
    """A fresh CA and client identity written under ``directory``, as the settings' three paths."""
    ca = trustme.CA()
    identity = ca.issue_cert("client")
    ca.cert_pem.write_to_path(directory / "ca.pem")
    identity.cert_chain_pems[0].write_to_path(directory / "cert.pem")
    identity.private_key_pem.write_to_path(directory / "key.pem")
    return {
        "tls_ca_path": str(directory / "ca.pem"),
        "tls_cert_path": str(directory / "cert.pem"),
        "tls_key_path": str(directory / "key.pem"),
    }


async def test_sandboxes_of_one_mtls_identity_share_a_client_and_a_rotated_identity_gets_its_own(
    tmp_path: Path,
) -> None:
    paths = _write_client_identity(tmp_path)
    settings = docker_settings(host="tcp://engine:2376", tls_verify=True, **paths)
    first = await DockerSandbox(settings=settings)._engine.client()
    assert await DockerSandbox(settings=settings)._engine.client() is first
    _write_client_identity(tmp_path)
    rotated = await DockerSandbox(settings=settings)._engine.client()
    assert rotated is not first
    await release_loop_bound_resources()
    assert first.connector.closed
    assert rotated.connector.closed


async def test_a_retire_leaves_the_loop_s_client_open() -> None:
    sandbox = DockerSandbox(settings=docker_settings(host="unix:///var/run/docker.sock"))
    client = await sandbox._engine.client()
    await close_retired_registries(advance_client_epoch())
    assert not client.connector.closed
    assert await sandbox._engine.client() is client
    await release_loop_bound_resources()


@pytest.mark.parametrize("host", ["unix:///var/run/docker.sock", "/var/run/docker.sock"])
async def test_a_socket_host_is_dialed_through_a_unix_connector(host: str) -> None:
    sandbox = DockerSandbox(settings=docker_settings(host=host))
    client = await sandbox._engine.client()
    assert client.docker_host == "unix://localhost"
    assert isinstance(client.connector, aiohttp.UnixConnector)
    assert client.connector.path == "/var/run/docker.sock"
    await release_loop_bound_resources()


async def test_an_mtls_host_is_dialed_over_https_through_a_tcp_connector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = DockerSandbox(settings=docker_settings(host="tcp://engine:2376", tls_verify=True))
    monkeypatch.setattr(
        sandbox._engine, "_load_client_identity", lambda settings: (ssl.create_default_context(), "identity")
    )
    client = await sandbox._engine.client()
    # Under mTLS the tcp:// endpoint is normalized to https:// so aiodocker runs TLS
    # over the client identity (a bare tcp:// would dial plaintext against :2376).
    assert client.docker_host == "https://engine:2376"
    assert isinstance(client.connector, aiohttp.TCPConnector)
    await release_loop_bound_resources()


@pytest.mark.parametrize("host", ["tcp://engine:2375", "https://engine:2376"])
async def test_a_network_host_without_verify_is_dialed_as_given_through_a_tcp_connector(host: str) -> None:
    sandbox = DockerSandbox(settings=docker_settings(host=host, tls_verify=False))
    client = await sandbox._engine.client()
    assert client.docker_host == host
    assert isinstance(client.connector, aiohttp.TCPConnector)
    await release_loop_bound_resources()


async def test_engine_connection_failure_names_host(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*_, **__):
        raise OSError("connection refused")

    monkeypatch.setattr(engine_connection, "rest_connector", _boom)
    sandbox = DockerSandbox(settings=docker_settings(host="tcp://engine:2376"))
    # The mTLS identity loads cleanly; the engine client's construction ITSELF refuses the
    # connection, so the raised error names SANDBOX_DOCKER_HOST — not the cert paths.
    monkeypatch.setattr(
        sandbox._engine, "_load_client_identity", lambda settings: (ssl.create_default_context(), "identity")
    )
    with pytest.raises(SandboxError, match=re.escape("SANDBOX_DOCKER_HOST 'tcp://engine:2376'")):
        await sandbox._engine.client()


def test_a_missing_client_identity_file_raises_naming_the_paths() -> None:
    sandbox = DockerSandbox(settings=docker_settings())
    settings = docker_settings(
        tls_ca_path="/nonexistent/ca.pem", tls_cert_path="/nonexistent/cert.pem", tls_key_path="/nonexistent/key.pem"
    )
    with pytest.raises(
        SandboxError,
        match=re.escape(
            "cannot load the Docker engine mTLS client identity from "
            "'/nonexistent/cert.pem' / '/nonexistent/key.pem' / '/nonexistent/ca.pem'"
        ),
    ):
        sandbox._engine._load_client_identity(settings)


# -- persistent create ----------------------------------------------------------


async def test_a_persistent_create_surfaces_an_engine_error_of_its_container_create(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    fake_docker.create_error = 500
    sandbox = docker_sandbox(fake_docker)

    with pytest.raises(SandboxError, match=r"docker engine error.*container create failed"):
        await sandbox.create_session(session_spec(workspace_key="wsCreateFails", durability="persistent"))
    assert workspace_volume_name("wsCreateFails") in fake_docker.store_volumes


# -- ensure helpers --------------------------------------------------------------


async def test_the_disks_that_stand_are_adopted(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    standing = {name: FakeVolume(name) for name in (workspace_volume_name("wsX"), home_volume_name("wsX"))}
    fake_docker.store_volumes.update(standing)
    sandbox = docker_sandbox(fake_docker)
    await sandbox._ensure_disks("wsX", session_spec(workspace_key="wsX", durability="persistent"))
    assert fake_docker.store_volumes == standing


async def test_a_failed_read_of_a_disk_is_loud(fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _boom(name):
        raise DockerError(500, "volume backend down")

    fake_docker.seed_image("img:1")
    monkeypatch.setattr(fake_docker.volumes, "get", _boom)
    sandbox = docker_sandbox(fake_docker)
    with pytest.raises(SandboxError, match="docker engine error"):
        await sandbox._ensure_disks("wsVe", session_spec(workspace_key="wsVe", durability="persistent"))
    assert fake_docker.store_volumes == {}


async def test_ensure_image_reraises_non_404(fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _boom(name):
        raise DockerError(500, "registry error")

    monkeypatch.setattr(fake_docker.images, "inspect", _boom)
    sandbox = DockerSandbox(docker=fake_docker, attach=fake_docker.attach_exec, settings=docker_settings())
    with pytest.raises(SandboxError, match="docker engine error"):
        await sandbox._ensure_image(fake_docker, "img:1", "missing")


async def test_ensure_image_pull_error_is_loud(fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _boom(*, from_image, **_):
        raise DockerError(500, "registry unreachable")

    monkeypatch.setattr(fake_docker.images, "pull", _boom)
    sandbox = DockerSandbox(docker=fake_docker, attach=fake_docker.attach_exec, settings=docker_settings())
    # Image absent and pull_policy allows pulling: a pull engine error is surfaced loudly.
    with pytest.raises(SandboxError, match="docker engine error"):
        await sandbox._ensure_image(fake_docker, "absent:1", "missing")


@pytest.mark.parametrize("tier", ["none", "internal", "egress"])
async def test_a_tier_network_that_stands_on_its_bridge_is_joined_as_it_is(
    fake_docker: FakeDocker, tier: SandboxNetwork
) -> None:
    config = build_network_config(tier)
    fake_docker.store_networks[config["Name"]] = {"Name": config["Name"], "Options": config["Options"]}
    sandbox = docker_sandbox(fake_docker)
    await sandbox._ensure_tier_network(fake_docker, tier)
    assert fake_docker.network_configs == []


async def test_a_tier_network_another_create_made_first_is_joined(
    fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = build_network_config("egress")
    create = fake_docker.networks.create

    async def _made_meanwhile(asked: dict[str, Any]) -> Any:
        await create(asked)
        raise DockerError(409, "network with name tai-sbx-egress already exists")

    monkeypatch.setattr(fake_docker.networks, "create", _made_meanwhile)
    await docker_sandbox(fake_docker)._ensure_tier_network(fake_docker, "egress")
    assert fake_docker.network_configs == [config]


@pytest.mark.parametrize("options", [{}, {"com.docker.network.bridge.name": "br-0123456789ab"}])
async def test_a_network_under_a_tier_s_name_on_another_bridge_is_refused(
    fake_docker: FakeDocker, options: dict[str, str]
) -> None:
    fake_docker.store_networks["tai-sbx-internal"] = {"Name": "tai-sbx-internal", "Options": options}
    sandbox = docker_sandbox(fake_docker)
    with pytest.raises(SandboxError, match=r"network 'tai-sbx-internal' is not the internal tier's: its bridge is"):
        await sandbox._ensure_tier_network(fake_docker, "internal")


async def test_a_network_whose_name_holds_a_tier_s_name_is_not_taken_for_it(fake_docker: FakeDocker) -> None:
    fake_docker.store_networks["tai-sbx-none-old"] = {"Name": "tai-sbx-none-old", "Options": {}}
    await docker_sandbox(fake_docker)._ensure_tier_network(fake_docker, "none")
    assert fake_docker.network_configs == [build_network_config("none")]


@pytest.mark.parametrize("act", ["list", "create"])
async def test_a_tier_network_the_engine_fails_to_read_or_make_is_loud(
    fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch, act: str
) -> None:
    async def _boom(*_: Any, **__: Any) -> Any:
        raise DockerError(500, "network driver failure")

    monkeypatch.setattr(fake_docker.networks, act, _boom)
    fake_docker.seed_image("img:1")
    with pytest.raises(SandboxError, match="docker engine error"):
        await docker_sandbox(fake_docker).create_session(session_spec())
    assert fake_docker.store_containers == []


# -- connection loudness on the primitives --------------------------------------


async def test_create_session_connection_failure_is_loud(
    fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_docker.seed_image("img:1")

    async def _refuse(config, *, name=None):
        raise OSError("connection reset")

    monkeypatch.setattr(fake_docker.containers, "create", _refuse)
    sandbox = docker_sandbox(fake_docker)
    with pytest.raises(SandboxError, match="SANDBOX_DOCKER_HOST"):
        await sandbox.create_session(session_spec(workspace_key="wsC"))


async def test_create_session_engine_error_is_typed(fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_docker.seed_image("img:1")

    async def _fail(config, *, name=None):
        raise DockerError(500, "daemon error creating container")

    monkeypatch.setattr(fake_docker.containers, "create", _fail)
    sandbox = docker_sandbox(fake_docker)
    with pytest.raises(SandboxError, match="docker engine error"):
        await sandbox.create_session(session_spec(workspace_key="wsErr"))


async def test_orphan_sweep_connection_failure_is_loud(
    fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _refuse(**_):
        raise OSError("connection reset")

    monkeypatch.setattr(fake_docker.containers, "list", _refuse)
    sandbox = DockerSandbox(docker=fake_docker, attach=fake_docker.attach_exec, settings=docker_settings())
    with pytest.raises(SandboxError, match="SANDBOX_DOCKER_HOST"):
        await sandbox.recover_orphans()


async def test_a_recovery_settles_every_dead_session_though_the_engine_refuses_to_delete_one_container(
    fake_docker: FakeDocker,
) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    kept = await sandbox.create_session(session_spec(workspace_key="wsKept", durability="persistent"))
    stuck = await sandbox.create_session(session_spec(workspace_key="wsStuck"))
    gone = await sandbox.create_session(session_spec(workspace_key="wsGone"))
    containers = {(await runtime_of(session)).id: session for session in (kept, stuck, gone)}
    for container in fake_docker.store_containers:
        container.stopped = True
        if containers[container.id] is stuck:
            container.delete_error = 500
    [refusing] = [container for container in fake_docker.store_containers if container.delete_error is not None]

    with pytest.raises(SandboxActsFailedError) as raised:
        await sandbox.recover_orphans()

    [failure] = raised.value.exceptions
    assert str(failure) == f"docker engine error [500]: delete {refusing.id}: engine error"
    assert failure.__notes__ == [
        f"the compute {refusing.id} of workspace wsStuck no longer stands: its state is exited",
        f'the act that failed: the removal of the compute {{"container": "{refusing.id}"}} on workspace wsStuck',
    ]
    slept = await sandbox.session_ledger.read_row(kept.id)
    assert slept is not None
    assert slept.state == "asleep"
    assert await sandbox.session_ledger.read_row(gone.id) is None
    assert [container.id for container in fake_docker.store_containers if not container.deleted] == [refusing.id]

    refusing.delete_error = None
    assert await sandbox.recover_orphans() == []
    assert refusing.deleted is True


# -- teardown error paths --------------------------------------------------------


async def test_a_reap_over_a_gone_container_ends_the_row(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    session = await sandbox.create_session(session_spec(workspace_key="wsRp"))
    fake_docker.store_containers[0].delete_error = 404

    expires_at = (await session.info()).expires_at
    assert expires_at is not None
    with moved_clock(sandbox, expires_at + timedelta(seconds=1)):
        assert await sandbox.reap() == [session.id]
    assert await sandbox.session_ledger.read_row(session.id) is None


async def test_the_explicit_destroy_of_a_container_another_worker_is_removing_goes_on_as_gone(
    fake_docker: FakeDocker,
) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    session = await sandbox.create_session(session_spec(workspace_key="wsRm", durability="persistent"))
    [container] = fake_docker.store_containers
    container.removing = True

    await sandbox.destroy_session(session.id)

    assert container.delete_calls == []
    assert fake_docker.store_volumes[workspace_volume_name("wsRm")].deleted


async def test_destroy_reraises_non_404_container_error(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    session = await sandbox.create_session(session_spec(workspace_key="wsDe"))
    fake_docker.store_containers[0].delete_error = 500
    with pytest.raises(SandboxError, match="docker engine error"):
        await sandbox.destroy_session(session.id)


async def test_destroy_reraises_non_404_volume_get_error(
    fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    session = await sandbox.create_session(session_spec(workspace_key="wsVg", durability="persistent"))

    async def _boom(name):
        raise DockerError(500, "volume lookup failed")

    # The container tears down cleanly; a non-404 failure looking up the durable volume
    # for removal is surfaced loudly, never swallowed.
    monkeypatch.setattr(fake_docker.volumes, "get", _boom)
    with pytest.raises(SandboxError, match="docker engine error"):
        await sandbox.destroy_session(session.id)


# -- the listing and the destroy of a compute ---------------------------------------


async def test_the_listing_names_each_session_container_with_its_key_durability_row_and_ref(
    fake_docker: FakeDocker,
) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    session = await sandbox.create_session(session_spec(workspace_key="wsLive"))
    unkeyed = FakeContainer(
        container_id="unkeyed-1", name=None, config={"Labels": {MARKER_SANDBOX: "1", MARKER_DURABILITY: "ephemeral"}}
    )
    fake_docker.store_containers.append(unkeyed)

    listed = await sandbox._list_objects()

    assert listed == [
        ListedCompute(
            workspace_key="wsLive",
            durability="ephemeral",
            row_id=session.id,
            provider_ref={"container": (await runtime_of(session)).id},
        )
    ]


async def test_the_listing_refuses_a_session_container_whose_markers_do_not_read(fake_docker: FakeDocker) -> None:
    sandbox = docker_sandbox(fake_docker)
    unread = FakeContainer(
        container_id="unread-1",
        name="tai-sbx-unread",
        config={"Labels": {MARKER_SANDBOX: "1", MARKER_WORKSPACE: "wsUnread", MARKER_DURABILITY: "ephemeral"}},
    )
    fake_docker.store_containers.append(unread)

    with pytest.raises(SandboxError, match="the session container unread-1 does not carry the kit's markers"):
        await sandbox._list_objects()
    assert unread.deleted is False


async def test_the_listing_leaves_a_stopped_session_container_out_and_removes_it(
    fake_docker: FakeDocker, caplog: pytest.LogCaptureFixture
) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    session = await sandbox.create_session(session_spec(workspace_key="wsLive"))
    stopped = FakeContainer(
        container_id="stopped-1",
        name="tai-sbx-stopped",
        config={
            "Labels": {
                MARKER_SANDBOX: "1",
                MARKER_NETWORK: "egress",
                MARKER_WORKSPACE: "wsStopped",
                MARKER_DURABILITY: "persistent",
            }
        },
    )
    stopped.stopped = True
    coming_up = FakeContainer(
        container_id="created-1",
        name="tai-sbx-coming-up",
        config={
            "Labels": {
                MARKER_SANDBOX: "1",
                MARKER_WORKSPACE: "wsComingUp",
                MARKER_DURABILITY: "ephemeral",
                MARKER_NETWORK: "egress",
                MARKER_ROW: "sbx-coming-up",
            }
        },
    )
    fake_docker.store_containers.extend([stopped, coming_up])

    with caplog.at_level(logging.WARNING, logger="tai42_kit.sandbox.fallen_compute"):
        listed = await sandbox._list_objects()

    assert listed == [
        ListedCompute(
            workspace_key="wsLive",
            durability="ephemeral",
            row_id=session.id,
            provider_ref={"container": (await runtime_of(session)).id},
        ),
        ListedCompute(
            workspace_key="wsComingUp",
            durability="ephemeral",
            row_id="sbx-coming-up",
            provider_ref={"container": "created-1"},
        ),
    ]
    assert stopped.deleted is True
    assert stopped.delete_calls == [{"force": True, "v": True}]
    assert any("wsStopped" in message and "exited" in message for message in caplog.messages)


async def test_the_listing_leaves_a_container_another_worker_is_removing_out_without_an_error_or_a_warning(
    fake_docker: FakeDocker, caplog: pytest.LogCaptureFixture
) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    session = await sandbox.create_session(session_spec(workspace_key="wsLive"))
    removing = FakeContainer(
        container_id="removing-1",
        name="tai-sbx-removing",
        config={
            "Labels": {
                MARKER_SANDBOX: "1",
                MARKER_NETWORK: "egress",
                MARKER_WORKSPACE: "wsRemoving",
                MARKER_DURABILITY: "ephemeral",
            }
        },
    )
    removing.removing = True
    fake_docker.store_containers.append(removing)

    with caplog.at_level(logging.WARNING, logger="tai42_kit.sandbox.fallen_compute"):
        listed = await sandbox._list_objects()

    assert listed == [
        ListedCompute(
            workspace_key="wsLive",
            durability="ephemeral",
            row_id=session.id,
            provider_ref={"container": (await runtime_of(session)).id},
        )
    ]
    assert not [message for message in caplog.messages if "wsRemoving" in message]


async def test_two_listings_that_read_one_stopped_container_log_its_removal_once(
    fake_docker: FakeDocker, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = DockerSandbox(docker=fake_docker, attach=fake_docker.attach_exec, settings=docker_settings())
    stopped = FakeContainer(
        container_id="stopped-2",
        name="tai-sbx-stopped-twice",
        config={
            "Labels": {
                MARKER_SANDBOX: "1",
                MARKER_NETWORK: "egress",
                MARKER_WORKSPACE: "wsStoppedTwice",
                MARKER_DURABILITY: "persistent",
            }
        },
    )
    stopped.stopped = True
    fake_docker.store_containers.append(stopped)
    read_once = await fake_docker.containers.list(all="true")

    async def _the_read_both_listings_made(**_kwargs: Any) -> list[FakeContainer]:
        return read_once

    monkeypatch.setattr(fake_docker.containers, "list", _the_read_both_listings_made)
    with caplog.at_level(logging.WARNING, logger="tai42_kit.sandbox.fallen_compute"):
        assert await sandbox._list_objects() == []
        assert await sandbox._list_objects() == []

    assert stopped.deleted is True
    assert len([message for message in caplog.messages if "wsStoppedTwice" in message]) == 1


async def test_the_destroy_of_a_compute_another_worker_is_removing_is_a_no_op(fake_docker: FakeDocker) -> None:
    sandbox = DockerSandbox(docker=fake_docker, attach=fake_docker.attach_exec, settings=docker_settings())
    removing = FakeContainer(
        container_id="removing-2",
        name="tai-sbx-removing",
        config={
            "Labels": {
                MARKER_SANDBOX: "1",
                MARKER_NETWORK: "egress",
                MARKER_WORKSPACE: "wsRemoving",
                MARKER_DURABILITY: "persistent",
            }
        },
    )
    removing.running = True
    fake_docker.store_containers.append(removing)
    removing.removing = True

    assert await sandbox._destroy_compute({"container": "removing-2"}) is False


async def test_the_destroy_of_a_compute_deletes_its_container_and_is_a_no_op_once_gone(
    fake_docker: FakeDocker,
) -> None:
    sandbox = DockerSandbox(docker=fake_docker, attach=fake_docker.attach_exec, settings=docker_settings())
    orphan = FakeContainer(
        container_id="orphan-1",
        name="tai-sbx-stray",
        config={"Labels": {MARKER_SANDBOX: "1", MARKER_WORKSPACE: "stray", MARKER_DURABILITY: "ephemeral"}},
    )
    fake_docker.store_containers.append(orphan)

    assert await sandbox._destroy_compute({"container": "orphan-1"}) is True
    assert await sandbox._destroy_compute({"container": "orphan-1"}) is False

    assert orphan.deleted is True
    assert orphan.delete_calls == [{"force": True, "v": True}]


async def test_the_destroy_of_a_compute_surfaces_an_engine_error(fake_docker: FakeDocker) -> None:
    sandbox = DockerSandbox(docker=fake_docker, attach=fake_docker.attach_exec, settings=docker_settings())
    orphan = FakeContainer(
        container_id="orphan-2",
        name="tai-sbx-bad",
        config={"Labels": {MARKER_SANDBOX: "1", MARKER_WORKSPACE: "bad", MARKER_DURABILITY: "ephemeral"}},
    )
    orphan.delete_error = 500
    fake_docker.store_containers.append(orphan)
    # A non-404 failure destroying an object is a genuine engine error: surfaced loudly.
    with pytest.raises(SandboxError, match="docker engine error"):
        await sandbox._destroy_compute({"container": "orphan-2"})


# -- get_file miss typing --------------------------------------------------------


async def test_get_file_404_raises_typed_not_found() -> None:
    container = FakeContainer(container_id="cGf", name=None, config={})
    session = container_session(container)
    # The workspace has no such path: the engine's archive endpoint 404s, which is a
    # genuine miss and surfaces as the typed subclass carrying the requested path.
    with pytest.raises(SandboxFileNotFoundError) as excinfo:
        await session._get_file("absent.txt")
    assert excinfo.value.path == "absent.txt"
    assert str(excinfo.value) == "sandbox file 'absent.txt' not found"


async def test_get_file_non_404_raises_base_sandbox_error() -> None:
    container = FakeContainer(container_id="cGe", name=None, config={})
    container.get_archive_error = 500
    session = container_session(container)
    # A non-404 engine error is a real fault, not a miss: it stays the base error and is
    # never mistaken for the not-found subclass.
    with pytest.raises(SandboxError) as excinfo:
        await session._get_file("note.txt")
    assert not isinstance(excinfo.value, SandboxFileNotFoundError)
