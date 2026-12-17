"""The sandbox tests' shared fixtures: the ledger's in-process Redis, the commands an image's scripts use, the
platform's resolver, and the failure of a ``process_namespace`` test run outside a process namespace of its own."""

from __future__ import annotations

import os
import socket
from collections.abc import Iterator
from pathlib import Path

import fakeredis
import pytest

from tai42_kit.net.name_lookup_testing import lookup_answering
from tai42_kit.sandbox.conformance_harness import ledger_on
from tai42_kit.sandbox.open_reach_testing import open_reach_in_force

from . import fake_network
from .host_tools import host_tool

_PROCESS_NAMESPACE_ENV = "TAI42_KIT_PROCESS_NAMESPACE"


@pytest.fixture
def own_process_namespace() -> None:
    """Fail the calling ``process_namespace`` test, naming ``TAI42_KIT_PROCESS_NAMESPACE``, unless it says the test runs
    in a process namespace of its own."""
    if os.environ.get(_PROCESS_NAMESPACE_ENV) not in ("1", "true", "True"):
        pytest.fail(
            f"{_PROCESS_NAMESPACE_ENV}=1 is not set: the exec scripts' /proc scan must see only the test's own "
            "processes, so this test runs in a process namespace of its own (`pytest -m process_namespace` in a "
            "`docker run --init` container, CONTRIBUTING.md); deselect it with -m 'not process_namespace'",
            pytrace=False,
        )


# Where a session image's commands come from: the host's own, or busybox's applets.
_COMMAND_SOURCES = ("host-commands", "busybox-commands")


# The ``ls`` on the host's PATH (coreutils on a Debian image), and busybox's applet, which a
# session image may carry instead: each lists an fd link it cannot read in its own way.
@pytest.fixture(params=_COMMAND_SOURCES)
def ls_command(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Run the test with the scripts' ``ls`` the one the param names, put first on PATH for the processes it starts."""
    if request.param == "host-commands":
        return
    busybox = host_tool("busybox")
    bin_dir: Path = tmp_path_factory.mktemp("busybox-ls")
    (bin_dir / "ls").symlink_to(busybox)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")


# The commands the kit runs in a compute, as an image carries them: the host's own, or busybox's applets alone.
_IMAGE_COMMANDS = ("sh", "dd", "cat", "env", "find", "stat")


@pytest.fixture(params=_COMMAND_SOURCES)
def image_path(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> str:
    """The PATH of an image whose commands are the ones the param names."""
    if request.param == "host-commands":
        return "/usr/bin:/bin"
    busybox = host_tool("busybox")
    bin_dir: Path = tmp_path_factory.mktemp("busybox-image")
    for command in _IMAGE_COMMANDS:
        (bin_dir / command).symlink_to(busybox)
    return str(bin_dir)


@pytest.fixture(autouse=True)
def ledger_redis() -> Iterator[fakeredis.FakeAsyncRedis]:
    """Every sandbox the test builds keeps its ledger on one in-process Redis with Lua, as two workers share one."""
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    with ledger_on(redis):
        yield redis


@pytest.fixture(autouse=True)
def open_reach() -> Iterator[None]:
    """Every test runs with the open reach in force."""
    with open_reach_in_force():
        yield


@pytest.fixture
def platform_resolver(monkeypatch: pytest.MonkeyPatch) -> None:
    """The platform's resolver is the fake network's."""
    monkeypatch.setattr(socket, "getaddrinfo", fake_network.getaddrinfo)


@pytest.fixture
def names(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    """The resolver's answers by name; an address resolves as itself, and a name that is not here does not resolve."""
    answers: dict[str, list[str]] = {}
    monkeypatch.setattr(socket, "getaddrinfo", lookup_answering(answers))
    return answers
