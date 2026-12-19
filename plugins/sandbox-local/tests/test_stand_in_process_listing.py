"""The stand-in ``cat`` of :mod:`fake_host` reads a session's processes as the session's pid namespace holds them."""

from __future__ import annotations

import subprocess
import sys

from tai42_kit.time_testing import poll_until

from tai42_sandbox_local.provider import LocalSandbox

from .conftest import session_spec
from .fake_host import FakeHost


async def test_a_session_that_ended_leaves_no_record_of_its_process_groups(
    sandbox: LocalSandbox, fake_host: FakeHost, stand_in_path: str
) -> None:
    session = await sandbox.create_session(session_spec())
    assert (await session.exec(["true"], timeout_seconds=30)).exit_code == 0
    [holder] = fake_host.holder_pids()
    entered = fake_host.bin / "entered" / str(holder)
    assert entered.exists()
    await session.destroy()
    await poll_until(lambda: not entered.exists())


async def test_a_process_that_is_gone_fails_the_read_as_the_host_s_cat_fails_it(
    sandbox: LocalSandbox, stand_in_path: str
) -> None:
    ended = subprocess.run(
        [sys.executable, "-c", "import os; print(os.getpid())"], capture_output=True, text=True, check=True
    )
    path = f"/proc/{ended.stdout.strip()}/cmdline"
    session = await sandbox.create_session(session_spec())
    try:
        read = await session.exec(["cat", path], timeout_seconds=30)
    finally:
        await session.destroy()
    assert (read.exit_code, read.stdout, read.stderr) == (1, "", f"cat: {path}: No such file or directory\n")
