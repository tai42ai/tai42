"""The way into a session's namespaces: the holder's files opened and proven its, closed on every way out, and the
command that enters them."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest
from tai42_contract.sandbox import SandboxError
from tai42_kit.sandbox import ComputeHolder
from tai42_kit.sandbox.host_compute_record import current_boot_id

from tai42_sandbox_local import namespace_entry
from tai42_sandbox_local.computes import RecordedHolder
from tai42_sandbox_local.namespace_entry import NamespaceEntry, NamespaceFiles


def own_holder() -> RecordedHolder:
    """This test process, standing in as a session's holder: its namespaces are the ones opened."""
    return RecordedHolder(process=ComputeHolder.of_process(os.getpid()), boot_id=current_boot_id())


def entry_of(holder: RecordedHolder) -> NamespaceEntry:
    return NamespaceEntry(session="/root/.tai-sandbox/ws.0a1b2c3d", holder=holder, nsenter="/bin/ns", setpriv="/bin/sp")


def open_descriptors() -> set[int]:
    return {int(fd) for fd in os.listdir("/proc/self/fd")}


@pytest.fixture
def dead_holder() -> RecordedHolder:
    """A holder that stood and is gone."""
    with subprocess.Popen(["sleep", "60"]) as process:
        holder = RecordedHolder(process=ComputeHolder.of_process(process.pid), boot_id=current_boot_id())
        process.kill()
    return holder


_GONE = "the namespace holder of session /root/.tai-sandbox/ws.0a1b2c3d is gone"


def test_the_holder_s_four_namespaces_are_opened_and_closed_with_the_block() -> None:
    before = open_descriptors()
    with entry_of(own_holder()).opened() as namespaces:
        opened = [os.readlink(f"/proc/self/fd/{fd}") for fd in namespaces.descriptors]
    assert opened == [os.readlink(f"/proc/self/ns/{name}") for name in ("user", "net", "mnt", "pid")]
    assert open_descriptors() == before


def test_the_files_are_closed_when_the_block_raises() -> None:
    before = open_descriptors()
    with pytest.raises(RuntimeError), entry_of(own_holder()).opened():
        raise RuntimeError("the spawn failed")
    assert open_descriptors() == before


def test_a_holder_that_is_gone_is_the_session_s_compute_gone(dead_holder: RecordedHolder) -> None:
    before = open_descriptors()
    with pytest.raises(SandboxError) as gone, entry_of(dead_holder).opened():
        pytest.fail("a gone holder's namespaces were entered")
    assert str(gone.value) == _GONE
    assert open_descriptors() == before


@pytest.mark.parametrize("differs", ["start", "boot"])
def test_a_pid_another_process_holds_now_is_the_holder_gone(differs: str) -> None:
    standing = own_holder()
    process = standing.process
    holder = (
        RecordedHolder(
            process=ComputeHolder(pid=process.pid, start_time=process.start_time + 1), boot_id=standing.boot_id
        )
        if differs == "start"
        else RecordedHolder(process=process, boot_id="another boot")
    )
    before = open_descriptors()
    with pytest.raises(SandboxError, match=f"^{re.escape(_GONE)}$"), entry_of(holder).opened():
        pytest.fail("another process's namespaces were entered")
    assert open_descriptors() == before


def test_a_file_that_cannot_be_opened_while_the_holder_stands_is_its_own_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opens: list[str] = []
    real_open = os.open

    def _open(path: str, flags: int) -> int:
        opens.append(path)
        if path.endswith("/mnt"):
            raise PermissionError(13, "Permission denied", path)
        return real_open(path, flags)

    monkeypatch.setattr(namespace_entry.os, "open", _open)
    before = open_descriptors()
    with pytest.raises(SandboxError) as refused, entry_of(own_holder()).opened():
        pytest.fail("namespaces were entered with one file missing")
    assert str(refused.value).startswith(
        "the namespaces of session /root/.tai-sandbox/ws.0a1b2c3d cannot be opened: [Errno 13] Permission denied"
    )
    assert [Path(path).name for path in opens] == ["user", "net", "mnt"]
    assert open_descriptors() == before


@pytest.mark.parametrize(("uid", "bounding"), [(1000, []), (0, ["--bounding-set=-all"])])
def test_the_command_enters_every_namespace_by_its_descriptor_and_drops_every_capability(
    monkeypatch: pytest.MonkeyPatch, uid: int, bounding: list[str]
) -> None:
    monkeypatch.setattr(namespace_entry.os, "geteuid", lambda: uid)
    command = entry_of(own_holder()).command(
        NamespaceFiles((7, 8, 9, 10)), cwd="/workspace/sub dir", argv=["sh", "-c", "echo $0", "x"]
    )
    assert command == [
        "/bin/ns",
        "--preserve-credentials",
        "--user=/proc/self/fd/7",
        "--net=/proc/self/fd/8",
        "--mount=/proc/self/fd/9",
        "--pid=/proc/self/fd/10",
        "--wdns=/workspace/sub dir",
        "--",
        "/bin/sp",
        *bounding,
        "--inh-caps=-all",
        "--ambient-caps=-all",
        "--no-new-privs",
        "--",
        "sh",
        "-c",
        "echo $0",
        "x",
    ]
