"""Engine construction, connection loudness, and the idempotent/race edge paths."""

from __future__ import annotations

import asyncio
import logging
import ssl
from datetime import timedelta
from typing import Any

import aiohttp  # pyright: ignore[reportMissingImports]
import pytest
from aiodocker.exceptions import DockerError  # pyright: ignore[reportMissingImports]
from tai42_contract.sandbox import SandboxError, SandboxFileNotFoundError
from tai42_kit.sandbox import MARKER_DURABILITY, MARKER_ROW, MARKER_SANDBOX, MARKER_WORKSPACE, ListedCompute
from tai42_kit.sandbox.conformance_harness import moved_clock, runtime_of

from tai42_sandbox_docker import engine_connection
from tai42_sandbox_docker.container_config import INTERNAL_NETWORK, home_volume_name, workspace_volume_name
from tai42_sandbox_docker.provider import DockerSandbox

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
        await client.close()
        await client.connector.close()


def test_each_event_loop_gets_an_engine_client_of_its_own() -> None:
    # A client's session is bound to the loop it first ran on; another loop's calls through it fail.
    sandbox = DockerSandbox(settings=docker_settings(host="unix:///var/run/docker.sock"))

    async def take_client() -> object:
        client = await sandbox._engine.client()
        assert await sandbox._engine.client() is client
        await sandbox._engine.close_client()
        return client

    assert asyncio.run(take_client()) is not asyncio.run(take_client())


async def test_closing_the_loop_s_client_closes_its_connector_and_the_next_call_builds_another() -> None:
    sandbox = DockerSandbox(settings=docker_settings(host="unix:///var/run/docker.sock"))
    client = await sandbox._engine.client()
    await sandbox._engine.close_client()
    assert client.connector.closed
    assert await sandbox._engine.client() is not client
    await sandbox._engine.close_client()


@pytest.mark.parametrize("host", ["unix:///var/run/docker.sock", "/var/run/docker.sock"])
async def test_a_socket_host_is_dialed_through_a_unix_connector(host: str) -> None:
    sandbox = DockerSandbox(settings=docker_settings(host=host))
    client = await sandbox._engine.client()
    assert client.docker_host == "unix://localhost"
    assert isinstance(client.connector, aiohttp.UnixConnector)
    assert client.connector.path == "/var/run/docker.sock"
    await client.close()
    await client.connector.close()


async def test_an_mtls_host_is_dialed_over_https_through_a_tcp_connector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = DockerSandbox(settings=docker_settings(host="tcp://engine:2376", tls_verify=True))
    monkeypatch.setattr(sandbox._engine, "_build_ssl_context", lambda settings: ssl.create_default_context())
    client = await sandbox._engine.client()
    # Under mTLS the tcp:// endpoint is normalized to https:// so aiodocker runs TLS
    # over the client identity (a bare tcp:// would dial plaintext against :2376).
    assert client.docker_host == "https://engine:2376"
    assert isinstance(client.connector, aiohttp.TCPConnector)
    await client.close()
    await client.connector.close()


@pytest.mark.parametrize("host", ["tcp://engine:2375", "https://engine:2376"])
async def test_a_network_host_without_verify_is_dialed_as_given_through_a_tcp_connector(host: str) -> None:
    sandbox = DockerSandbox(settings=docker_settings(host=host, tls_verify=False))
    client = await sandbox._engine.client()
    assert client.docker_host == host
    assert isinstance(client.connector, aiohttp.TCPConnector)
    await client.close()
    await client.connector.close()


async def test_engine_connection_failure_names_host(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*_, **__):
        raise OSError("connection refused")

    monkeypatch.setattr(engine_connection, "rest_connector", _boom)
    sandbox = DockerSandbox(settings=docker_settings(host="tcp://engine:2376"))
    # The mTLS identity loads cleanly; the engine client's construction ITSELF refuses the
    # connection, so the raised error names SANDBOX_DOCKER_HOST — not the cert paths.
    monkeypatch.setattr(sandbox._engine, "_build_ssl_context", lambda settings: None)
    with pytest.raises(SandboxError, match="SANDBOX_DOCKER_HOST"):
        await sandbox._engine.client()


def test_build_ssl_context_missing_certs_raises() -> None:
    sandbox = DockerSandbox(settings=docker_settings())
    with pytest.raises(SandboxError, match="mTLS client identity"):
        sandbox._engine._build_ssl_context(docker_settings(tls_ca_path="/nonexistent/ca.pem"))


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


async def test_a_failed_read_of_a_disk_is_loud(fake_docker: FakeDocker) -> None:
    async def _boom(name):
        raise DockerError(500, "volume backend down")

    fake_docker.seed_image("img:1")
    fake_docker.volumes.get = _boom  # type: ignore[method-assign]
    sandbox = docker_sandbox(fake_docker)
    with pytest.raises(SandboxError, match="docker engine error"):
        await sandbox._ensure_disks("wsVe", session_spec(workspace_key="wsVe", durability="persistent"))
    assert fake_docker.store_volumes == {}


async def test_ensure_image_reraises_non_404(fake_docker: FakeDocker) -> None:
    async def _boom(name):
        raise DockerError(500, "registry error")

    fake_docker.images.inspect = _boom  # type: ignore[method-assign]
    sandbox = DockerSandbox(docker=fake_docker, attach=fake_docker.attach_exec, settings=docker_settings())
    with pytest.raises(SandboxError, match="docker engine error"):
        await sandbox._ensure_image(fake_docker, "img:1", "missing")


async def test_ensure_image_pull_error_is_loud(fake_docker: FakeDocker) -> None:
    async def _boom(*, from_image, **_):
        raise DockerError(500, "registry unreachable")

    fake_docker.images.pull = _boom  # type: ignore[method-assign]
    sandbox = DockerSandbox(docker=fake_docker, attach=fake_docker.attach_exec, settings=docker_settings())
    # Image absent and pull_policy allows pulling: a pull engine error is surfaced loudly.
    with pytest.raises(SandboxError, match="docker engine error"):
        await sandbox._ensure_image(fake_docker, "absent:1", "missing")


async def test_ensure_internal_network_adopts_existing(fake_docker: FakeDocker) -> None:
    fake_docker.store_networks.add(INTERNAL_NETWORK)
    sandbox = DockerSandbox(docker=fake_docker, attach=fake_docker.attach_exec, settings=docker_settings())
    await sandbox._ensure_internal_network(fake_docker)
    assert fake_docker.network_configs == []  # nothing created


async def test_ensure_internal_network_loses_create_race(fake_docker: FakeDocker) -> None:
    async def _conflict(config):
        raise DockerError(409, "network already exists")

    fake_docker.networks.create = _conflict  # type: ignore[method-assign]
    sandbox = DockerSandbox(docker=fake_docker, attach=fake_docker.attach_exec, settings=docker_settings())
    await sandbox._ensure_internal_network(fake_docker)  # adopts, no raise


async def test_ensure_internal_network_create_error_is_loud(fake_docker: FakeDocker) -> None:
    async def _boom(config):
        raise DockerError(500, "network driver failure")

    fake_docker.networks.create = _boom  # type: ignore[method-assign]
    sandbox = DockerSandbox(docker=fake_docker, attach=fake_docker.attach_exec, settings=docker_settings())
    # A non-409 create failure is a genuine engine error, not a lost race: surfaced loudly.
    with pytest.raises(SandboxError, match="docker engine error"):
        await sandbox._ensure_internal_network(fake_docker)


# -- connection loudness on the primitives --------------------------------------


async def test_create_session_connection_failure_is_loud(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")

    async def _refuse(config, *, name=None):
        raise OSError("connection reset")

    fake_docker.containers.create = _refuse  # type: ignore[method-assign]
    sandbox = docker_sandbox(fake_docker)
    with pytest.raises(SandboxError, match="SANDBOX_DOCKER_HOST"):
        await sandbox.create_session(session_spec(workspace_key="wsC"))


async def test_create_session_engine_error_is_typed(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")

    async def _fail(config, *, name=None):
        raise DockerError(500, "daemon error creating container")

    fake_docker.containers.create = _fail  # type: ignore[method-assign]
    sandbox = docker_sandbox(fake_docker)
    with pytest.raises(SandboxError, match="docker engine error"):
        await sandbox.create_session(session_spec(workspace_key="wsErr"))


async def test_orphan_sweep_connection_failure_is_loud(fake_docker: FakeDocker) -> None:
    async def _refuse(**_):
        raise OSError("connection reset")

    fake_docker.containers.list = _refuse  # type: ignore[method-assign]
    sandbox = DockerSandbox(docker=fake_docker, attach=fake_docker.attach_exec, settings=docker_settings())
    with pytest.raises(SandboxError, match="SANDBOX_DOCKER_HOST"):
        await sandbox.recover_orphans()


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


async def test_destroy_reraises_non_404_volume_get_error(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    session = await sandbox.create_session(session_spec(workspace_key="wsVg", durability="persistent"))

    async def _boom(name):
        raise DockerError(500, "volume lookup failed")

    # The container tears down cleanly; a non-404 failure looking up the durable volume
    # for removal is surfaced loudly, never swallowed.
    fake_docker.volumes.get = _boom  # type: ignore[method-assign]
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


async def test_the_listing_leaves_a_stopped_session_container_out_and_removes_it(
    fake_docker: FakeDocker, caplog: pytest.LogCaptureFixture
) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    session = await sandbox.create_session(session_spec(workspace_key="wsLive"))
    stopped = FakeContainer(
        container_id="stopped-1",
        name="tai-sbx-stopped",
        config={"Labels": {MARKER_SANDBOX: "1", MARKER_WORKSPACE: "wsStopped", MARKER_DURABILITY: "persistent"}},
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
        config={"Labels": {MARKER_SANDBOX: "1", MARKER_WORKSPACE: "wsRemoving", MARKER_DURABILITY: "ephemeral"}},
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
        config={"Labels": {MARKER_SANDBOX: "1", MARKER_WORKSPACE: "wsStoppedTwice", MARKER_DURABILITY: "persistent"}},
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
        config={"Labels": {MARKER_SANDBOX: "1", MARKER_WORKSPACE: "wsRemoving", MARKER_DURABILITY: "persistent"}},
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
