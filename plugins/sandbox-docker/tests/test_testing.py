"""The conformance suite's reader of a session's engine objects, on the in-memory engine."""

from __future__ import annotations

import json
from typing import Any

import pytest
from tai42_contract.sandbox import SandboxError
from tai42_kit.sandbox import MARKER_WORKSPACE

from tai42_sandbox_docker import testing as testing_module
from tai42_sandbox_docker.testing import session_objects_reader

from .conftest import FakeDocker, docker_sandbox, docker_settings, session_spec


class _Connector:
    async def close(self) -> None:
        return None


class _ReaderClient:
    """``fake_docker`` as the loop's shared client of the engine: its containers, and a close the release owns."""

    def __init__(self, fake_docker: FakeDocker) -> None:
        self.containers = fake_docker.containers
        self.connector = _Connector()
        self.closed = False

    async def close(self) -> None:
        self.closed = True


@pytest.fixture
def reader_client(fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch) -> _ReaderClient:
    client = _ReaderClient(fake_docker)

    class _Engine:
        def __init__(self, settings: Any) -> None:
            pass

        async def client(self) -> _ReaderClient:
            return client

    monkeypatch.setattr(testing_module, "EngineConnection", _Engine)
    return client


async def test_the_reader_shows_the_container_of_the_row_s_workspace_alone(
    fake_docker: FakeDocker, reader_client: _ReaderClient
) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    session = await sandbox.create_session(session_spec(workspace_key="wsShown"))
    await sandbox.create_session(session_spec(workspace_key="wsBeside"))

    shown = await session_objects_reader(docker_settings())(await sandbox.read_session(session.id))

    assert [json.loads(line)["Config"]["Labels"][MARKER_WORKSPACE] for line in shown.splitlines()] == ["wsShown"]
    assert not reader_client.closed


async def test_the_reader_of_a_workspace_no_container_carries_raises(
    fake_docker: FakeDocker, reader_client: _ReaderClient
) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    session = await sandbox.create_session(session_spec(workspace_key="wsGone"))
    row = await sandbox.read_session(session.id)
    await session.destroy()

    with pytest.raises(SandboxError, match="the engine shows no container for workspace wsGone"):
        await session_objects_reader(docker_settings())(row)
    assert not reader_client.closed
