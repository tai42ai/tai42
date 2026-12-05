"""The sandbox tests' shared fixtures: the ledger's in-process Redis, and the ``ls`` the exec group scripts use."""

from __future__ import annotations

import os
import shutil
from collections.abc import Iterator
from pathlib import Path

import fakeredis
import pytest

from tai42_kit.sandbox.conformance_harness import ledger_on

# The ``ls`` on the host's PATH (coreutils on a Debian image), and busybox's applet, which a
# session image may carry instead: each lists an fd link it cannot read in its own way.
_LS_COMMANDS = ("ls-on-path", "busybox-ls")


@pytest.fixture(params=_LS_COMMANDS)
def ls_command(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Run the test with the scripts' ``ls`` the one the param names, put first on PATH for the processes it starts."""
    if request.param == "ls-on-path":
        return
    busybox = shutil.which("busybox")
    if busybox is None:
        pytest.skip("busybox is not on this host")
    bin_dir: Path = tmp_path_factory.mktemp("busybox-ls")
    (bin_dir / "ls").symlink_to(busybox)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")


@pytest.fixture(autouse=True)
def ledger_redis() -> Iterator[fakeredis.FakeAsyncRedis]:
    """Every sandbox the test builds keeps its ledger on one in-process Redis with Lua, as two workers share one."""
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    with ledger_on(redis):
        yield redis
