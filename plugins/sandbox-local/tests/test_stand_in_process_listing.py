"""The stand-in tools' record of a session's process groups, and the stand-in ``cat`` of :mod:`fake_host` that reads
a session's processes by it as the session's pid namespace holds them."""

from __future__ import annotations

import fcntl
import os
import subprocess
import sys
from pathlib import Path

from tai42_kit.time_testing import WAIT_TIMEOUT_S, poll_until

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


def _holds_open(pid: int, path: Path) -> bool:
    """Whether our child ``pid`` holds ``path`` open.

    One that ended holds nothing: its descriptors are gone, and unreadable once it exited unreaped.
    """
    try:
        descriptors = os.listdir(f"/proc/{pid}/fd")
    except (FileNotFoundError, PermissionError):
        return False
    held = str(path.resolve())
    for descriptor in descriptors:
        try:
            if os.readlink(f"/proc/{pid}/fd/{descriptor}") == held:
                return True
        except FileNotFoundError:
            continue
    return False


async def test_an_entry_waiting_on_the_record_while_the_session_ends_is_refused(
    sandbox: LocalSandbox, fake_host: FakeHost, stand_in_path: str
) -> None:
    session = await sandbox.create_session(session_spec())
    [holder] = fake_host.holder_pids()
    record = fake_host.bin / "entered" / str(holder)
    # The session's end as ``unshare`` makes it: the record's lock taken, then the record dropped under it.
    ending = os.open(record, os.O_RDONLY)
    try:
        fcntl.flock(ending, fcntl.LOCK_EX)
        entry = subprocess.Popen(
            [
                str(fake_host.bin / "nsenter"),
                f"--user=/proc/{holder}/ns/user",
                "--wdns=/tmp",
                "--",
                "setpriv",
                "--",
                "true",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            # A group of its own: an entry records its group, which the session's end kills.
            start_new_session=True,
        )
        await poll_until(lambda: _holds_open(entry.pid, record))
        record.unlink()
    finally:
        os.close(ending)
    try:
        _, stderr = entry.communicate(timeout=WAIT_TIMEOUT_S)
    finally:
        await session.destroy()
    assert (entry.returncode, stderr) == (1, "nsenter: reassociate to namespaces failed: Invalid argument\n")
    assert not record.exists()
