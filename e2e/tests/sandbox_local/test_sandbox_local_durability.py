"""A local session's two directories, its sleep and wake, and its end, on this host.

The workspace and the home are host directories the session's root mounts at ``/workspace`` and at the
spec's home path; a persistent session's are ``<root>/tai-sbx.<key>.workspace`` and ``.home`` and outlive
its compute. A compute is its directory under ``<root>/.tai-sandbox``, holding the root's mount point and
the record naming its namespace holder; it goes with the compute, and the holder's death ends every process
of the session.
"""

from __future__ import annotations

import os
import shutil
import signal
import uuid
from pathlib import Path

import pytest
from tai42_contract.sandbox import SandboxDiskLostError, SandboxSession

from tai42_e2e.waiting import wait_for

from ._support import SESSION_HOME, LocalSandbox, compute_directory, holder_pid, session_spec, shell

pytestmark = [pytest.mark.backendless, pytest.mark.needs("no-stack")]


def _running(marker: str) -> bool:
    """Whether a process of the host has a command line carrying ``marker``."""
    return any(entry.name.isdigit() and marker.encode() in _command_line(entry) for entry in Path("/proc").iterdir())


def _command_line(process: Path) -> bytes:
    try:
        return (process / "cmdline").read_bytes()
    except (FileNotFoundError, ProcessLookupError):
        # The process ended since the listing.
        return b""


async def _leave_running(session: SandboxSession) -> str:
    """Start in ``session`` a command that leaves its exec's process group and outlives the exec; its marker."""
    seconds = f"{300 + uuid.uuid4().int % 600}.{uuid.uuid4().int % 1000}"
    left = await shell(session, f"setsid sleep {seconds} </dev/null >/dev/null 2>&1 &")
    assert left.exit_code == 0, left.stderr
    marker = f"sleep\0{seconds}\0"
    wait_for(lambda: _running(marker), deadline=15, message="the command the exec left never ran")
    return marker


async def test_the_two_directories_stand_at_the_workspace_and_the_home(sandbox: LocalSandbox, local_root: Path) -> None:
    session = await sandbox.create_session(session_spec("dirs", durability="persistent"))
    written = await shell(
        session, 'echo "$HOME"; pwd; echo w > /workspace/w.txt; echo h > "$HOME/h.txt"; ls -A "$HOME"'
    )
    assert written.exit_code == 0, written.stderr
    home, workdir, *listed = written.stdout.split()
    assert (home, workdir) == (SESSION_HOME, "/workspace")
    assert "h.txt" in listed
    assert (local_root / "tai-sbx.dirs.workspace" / "w.txt").read_text() == "w\n"
    assert (local_root / "tai-sbx.dirs.home" / "h.txt").read_text() == "h\n"
    # The host has no such home: the session's is its own mount and nothing of the host's.
    assert not Path(SESSION_HOME).exists()


async def test_sleep_and_wake_keep_both_directories(sandbox: LocalSandbox) -> None:
    spec = session_spec("wake", durability="persistent")
    session = await sandbox.create_session(spec)
    assert (await shell(session, 'echo kept > /workspace/w.txt; echo kept > "$HOME/h.txt"')).exit_code == 0
    await sandbox.sleep_session(session.id)
    assert (await sandbox.read_session(session.id)).state == "asleep"
    woken = await sandbox.create_session(spec)
    assert woken.id == session.id
    read = await shell(woken, 'cat /workspace/w.txt "$HOME/h.txt"')
    assert read.stdout == "kept\nkept\n", read.stderr


@pytest.mark.parametrize("loss", ["removed", "emptied"])
async def test_a_wake_over_a_lost_workspace_is_refused_and_makes_no_directory(
    sandbox: LocalSandbox, local_root: Path, loss: str
) -> None:
    spec = session_spec(f"lost-{loss}", durability="persistent")
    session = await sandbox.create_session(spec)
    await sandbox.sleep_session(session.id)
    workspace = local_root / f"tai-sbx.lost-{loss}.workspace"
    shutil.rmtree(workspace)
    if loss == "emptied":
        workspace.mkdir()
    with pytest.raises(SandboxDiskLostError, match="workspace lost: no marker"):
        await sandbox.create_session(spec)
    assert workspace.exists() is (loss == "emptied")
    if loss == "emptied":
        assert list(workspace.iterdir()) == []
    assert list((local_root / ".tai-sandbox").glob(f"lost-{loss}.*")) == []


async def test_a_destroy_ends_a_command_that_outlived_its_exec_and_removes_the_compute(sandbox: LocalSandbox) -> None:
    session = await sandbox.create_session(session_spec("outlived"))
    compute = compute_directory(await sandbox.read_session(session.id))
    assert (compute / "root").is_dir()
    assert (compute / "compute.json").is_file()
    marker = await _leave_running(session)
    await session.destroy()
    wait_for(lambda: not _running(marker), deadline=15, message="the command outlived the destroy")
    assert not compute.exists()


async def test_a_killed_holder_ends_the_session_and_the_next_recovery_removes_its_compute(
    sandbox: LocalSandbox,
) -> None:
    session = await sandbox.create_session(session_spec("killed"))
    row = await sandbox.read_session(session.id)
    compute = compute_directory(row)
    marker = await _leave_running(session)
    os.kill(holder_pid(row), signal.SIGKILL)
    wait_for(lambda: not _running(marker), deadline=15, message="a process outlived its holder")
    assert compute.exists()
    await sandbox.recover_orphans()
    assert not compute.exists()
