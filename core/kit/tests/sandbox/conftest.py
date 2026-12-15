"""The sandbox tests' shared fixtures: the ledger's in-process Redis, and the commands an image's scripts use."""

from __future__ import annotations

import os
import shutil
from collections.abc import Iterator
from pathlib import Path

import fakeredis
import pytest

from tai42_kit.sandbox.conformance_harness import ledger_on

# Where a session image's commands come from: the host's own, or busybox's applets.
_COMMAND_SOURCES = ("host-commands", "busybox-commands")


def _busybox() -> str:
    """The host's busybox; a host without it fails the busybox cases."""
    busybox = shutil.which("busybox")
    if busybox is None:
        pytest.fail("busybox is not on this host: the busybox-commands cases need it")
    return busybox


# The ``ls`` on the host's PATH (coreutils on a Debian image), and busybox's applet, which a
# session image may carry instead: each lists an fd link it cannot read in its own way.
@pytest.fixture(params=_COMMAND_SOURCES)
def ls_command(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Run the test with the scripts' ``ls`` the one the param names, put first on PATH for the processes it starts."""
    if request.param == "host-commands":
        return
    busybox = _busybox()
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
    busybox = _busybox()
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
