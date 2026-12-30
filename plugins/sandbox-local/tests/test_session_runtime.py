"""The runtime session of a compute, built over this test process as its holder: every exec handed to the tool that
enters the holder's namespaces, with the namespaces' descriptors, and every file act on the host's workspace
directory.

The tool is a stand-in that reports what it was started with, so nothing here needs a host that makes namespaces;
that a real holder's namespaces are entered is shown where they can be made.
"""

from __future__ import annotations

import io
import json
import os
import re
import stat
import sys
import tarfile
from pathlib import Path

import pytest
from tai42_contract.sandbox import SandboxError, SandboxStreamChunk, SandboxStreamExit
from tai42_kit.sandbox import ComputeHolder, HostExecHandle
from tai42_kit.sandbox.host_compute_record import current_boot_id
from tai42_kit.sandbox.session import PathEntry

from tai42_sandbox_local.computes import RecordedHolder
from tai42_sandbox_local.execs import ComputeExecs
from tai42_sandbox_local.namespace_entry import NamespaceEntry
from tai42_sandbox_local.sessions import LocalSandboxSession

from .conftest import local_sandbox

_SESSION = "/root/.tai-sandbox/ws.0a1b2c3d"
# The id of the session whose runtime it is, which its namespace entry names.
_ROW = "sbx-ws"

# Reports, as one line of JSON, its argv, its directory, the environment it was started with and what each
# namespace descriptor it was handed names.
_REPORTING_TOOL = """\
import json, os, sys
names = {}
for argument in sys.argv[1:]:
    option, _, path = argument.partition("=")
    if path.startswith("/proc/self/fd/"):
        names[option] = os.readlink(path)
with open("/proc/self/environ", "rb") as environ:
    env = [entry.decode() for entry in environ.read().split(b"\\0") if entry]
print(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(), "env": env, "namespaces": names}))
"""


@pytest.fixture
def disk(tmp_path: Path) -> Path:
    directory = tmp_path / "disk"
    directory.mkdir()
    return Path(os.path.realpath(directory))


@pytest.fixture
def nsenter(tmp_path: Path) -> Path:
    tool = tmp_path / "nsenter"
    tool.write_text(f"#!{sys.executable}\n{_REPORTING_TOOL}")
    tool.chmod(0o755)
    return tool


def _runtime(disk: Path, nsenter: str, holder: RecordedHolder | None = None) -> LocalSandboxSession:
    standing = holder or RecordedHolder(process=ComputeHolder.of_process(os.getpid()), boot_id=current_boot_id())
    return LocalSandboxSession(
        sandbox=local_sandbox(),
        session_id=_SESSION,
        entry=NamespaceEntry(owner=f"session {_ROW}", holder=standing, nsenter=nsenter, setpriv="/usr/bin/setpriv"),
        workspace_disk=str(disk),
        home_path="/home/user",
        base_path="/opt/session/bin",
        execs=ComputeExecs(_SESSION),
    )


@pytest.fixture
def runtime(disk: Path, nsenter: Path) -> LocalSandboxSession:
    return _runtime(disk, str(nsenter))


def _namespaces_held() -> list[str]:
    """The namespace files this process holds open."""
    held = []
    for fd in os.listdir("/proc/self/fd"):
        try:
            target = os.readlink(f"/proc/self/fd/{fd}")
        except FileNotFoundError:
            continue
        if target.partition(":")[0] in {"user", "net", "mnt", "pid"}:
            held.append(target)
    return held


# -- what an exec sees -----------------------------------------------------------


def test_an_exec_finds_its_disks_and_private_directory_where_the_session_s_root_mounts_them(
    runtime: LocalSandboxSession,
) -> None:
    assert (runtime.workspace_path, runtime.home_path, runtime.private_dir_path) == (
        "/workspace",
        "/home/user",
        "/.tai42",
    )


# -- the exec's way in -------------------------------------------------------------


async def test_an_exec_is_handed_whole_to_the_entry_with_the_holder_s_namespaces_and_the_path_alone(
    runtime: LocalSandboxSession, nsenter: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A provider that is not root: the entry's command differs for one that is.
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    wrapped = ["sh", "-c", 'exec "$@"', "tai-exec", "/.tai42/tai-env", "0", "cat", "a file"]
    result = await runtime._exec(wrapped, cwd="/workspace/sub", timeout_seconds=30, max_output_bytes=1 << 20)
    assert (result.exit_code, result.stderr) == (0, "")
    seen = json.loads(result.stdout)
    assert seen["argv"][seen["argv"].index("--") + 1 :] == [
        "/usr/bin/setpriv",
        "--pdeathsig=KILL",
        "--inh-caps=-all",
        "--ambient-caps=-all",
        "--no-new-privs",
        "--",
        *wrapped,
    ]
    assert "--wdns=/workspace/sub" in seen["argv"]
    assert seen["namespaces"] == {
        f"--{option}": os.readlink(f"/proc/self/ns/{name}")
        for option, name in (("user", "user"), ("net", "net"), ("mount", "mnt"), ("pid", "pid"))
    }
    assert (seen["cwd"], seen["env"]) == ("/", ["PATH=/opt/session/bin"])
    assert _namespaces_held() == []


async def test_an_interactive_exec_is_handed_to_the_entry_the_same_way(
    runtime: LocalSandboxSession,
) -> None:
    handle = await runtime._exec_start(["sleep", "1"], cwd="/workspace", timeout_seconds=30)
    assert isinstance(handle, HostExecHandle)
    assert _namespaces_held() == []
    try:
        items = [item async for item in handle.output]
    finally:
        await handle.kill()
    [output, ended] = items
    assert isinstance(output, SandboxStreamChunk)
    seen = json.loads(output.data)
    assert seen["argv"][-2:] == ["sleep", "1"]
    assert len(seen["namespaces"]) == 4
    assert ended == SandboxStreamExit(exit_code=0)


async def test_an_entry_the_host_cannot_start_is_an_error_naming_it_and_leaves_no_descriptor(
    disk: Path, tmp_path: Path
) -> None:
    runtime = _runtime(disk, str(tmp_path / "no-such-tool"))
    with pytest.raises(SandboxError, match=r"^sandbox exec could not spawn '.*/no-such-tool': "):
        await runtime._exec(["true"], cwd="/workspace", timeout_seconds=30, max_output_bytes=1 << 20)
    assert _namespaces_held() == []


async def test_an_exec_in_a_session_whose_holder_is_gone_fails_and_starts_nothing(
    disk: Path, nsenter: Path, tmp_path: Path
) -> None:
    ran = tmp_path / "ran"
    nsenter.write_text(f"#!{sys.executable}\nopen({str(ran)!r}, 'w').close()\n")
    standing = ComputeHolder.of_process(os.getpid())
    gone = RecordedHolder(
        process=ComputeHolder(pid=standing.pid, start_time=standing.start_time + 1), boot_id=current_boot_id()
    )
    runtime = _runtime(disk, str(nsenter), gone)
    with pytest.raises(SandboxError, match=f"^{re.escape(f'the namespace holder of session {_ROW} is gone')}$"):
        await runtime._exec(["true"], cwd="/workspace", timeout_seconds=30, max_output_bytes=1 << 20)
    with pytest.raises(SandboxError, match=r"is gone$"):
        await runtime._exec_start(["true"], cwd="/workspace", timeout_seconds=30)
    assert not ran.exists()


# -- the files door ------------------------------------------------------------------


async def test_a_file_act_reaches_the_host_directory_mounted_at_the_workspace(
    runtime: LocalSandboxSession, disk: Path
) -> None:
    await runtime._put_file("/workspace/made/note.txt", b"note", existing_directory="/workspace")
    assert (disk / "made" / "note.txt").read_bytes() == b"note"
    assert await runtime._get_file("/workspace/made/note.txt") == b"note"
    (disk / "link").symlink_to("/workspace/made")
    assert await runtime._stat("/workspace/link") == PathEntry("symlink", "/workspace/made")
    assert await runtime._stat("/workspace") == PathEntry("directory", None)
    assert await runtime._stat("/workspace/nothing") is None
    assert [entry.name for entry in await runtime._list_dir("/workspace")] == ["link", "made"]


@pytest.mark.parametrize("path", ["/tmp/x", "/workspacex", "/home/user/x", "workspace/x"])
async def test_a_path_outside_the_workspace_reaches_no_host_file(runtime: LocalSandboxSession, path: str) -> None:
    with pytest.raises(
        SandboxError, match=f"^{re.escape(f'path {path!r} is outside the workspace of session {_SESSION}')}$"
    ):
        await runtime._stat(path)


async def test_a_directory_is_got_as_dot_and_its_entries_and_put_back_as_it_was(
    runtime: LocalSandboxSession, disk: Path
) -> None:
    source = disk / "source"
    (source / "sub").mkdir(parents=True)
    (source / "sub" / "file").write_bytes(b"bytes")
    (source / "sub" / "file").chmod(0o640)
    os.mkfifo(source / "pipe")
    (source / "out").symlink_to("/etc/elsewhere")
    stream = await runtime._get_directory("/workspace/source")
    with tarfile.open(fileobj=io.BytesIO(stream)) as archive:
        assert sorted(archive.getnames()) == [".", "./out", "./pipe", "./sub", "./sub/file"]
    await runtime._put_directory("/workspace/copy", stream, existing_directory="/workspace")
    copy = disk / "copy"
    assert (copy / "sub" / "file").read_bytes() == b"bytes"
    assert stat.S_IMODE((copy / "sub" / "file").stat().st_mode) == 0o640
    assert stat.S_ISFIFO((copy / "pipe").lstat().st_mode)
    assert os.readlink(copy / "out") == "/etc/elsewhere"


async def test_a_directory_get_carries_a_second_name_of_a_file_as_a_hard_link(
    runtime: LocalSandboxSession, disk: Path
) -> None:
    source = disk / "source"
    source.mkdir()
    (source / "file").write_bytes(b"bytes")
    os.link(source / "file", source / "hard")
    with tarfile.open(fileobj=io.BytesIO(await runtime._get_directory("/workspace/source"))) as archive:
        members = {member.name: member for member in archive.getmembers()}
    assert {members["./hard"].islnk(), members["./file"].islnk()} == {True, False}


async def test_a_directory_put_lays_a_member_through_a_link_where_the_session_sees_it(
    runtime: LocalSandboxSession, disk: Path
) -> None:
    (disk / "inner").mkdir()
    (disk / "sub").symlink_to("/workspace/inner")
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        member = tarfile.TarInfo("./sub/file")
        member.size = len(b"bytes")
        archive.addfile(member, io.BytesIO(b"bytes"))
    await runtime._put_directory("/workspace", buffer.getvalue(), existing_directory="/workspace")
    assert (disk / "inner" / "file").read_bytes() == b"bytes"
    assert os.readlink(disk / "sub") == "/workspace/inner"
