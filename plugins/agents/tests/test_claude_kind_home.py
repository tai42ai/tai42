"""Writes under the session's home: the exec each one is, the bytes it carries, and each way it fails."""

from __future__ import annotations

import asyncio
import io
import os
import signal
import subprocess
import tarfile
import threading
import time
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

import pytest
from tai42_contract.sandbox import ExecResult, SandboxExecTimeoutError

from tai42_agents.claude_code.engine.commands import WORKSPACE_VARIABLE, Command
from tai42_agents.claude_code.kind import home
from tai42_agents.claude_code.kind.home import (
    SessionCommandError,
    read_session_home,
    replace_home_tree,
    run_engine_command,
    run_session_command,
    write_engine_code,
    write_home_file,
    write_home_tree,
)

from ._session_runtime_fake import ENGINE_HOME, SESSION_HOME, ExecCall, FakeSessionSandbox, exited
from ._waits import DEADLINE_SECONDS, wait_until

ENGINE_DIRECTORY = Path(home.__file__).parents[1] / "engine"


def _unpacked(stream: bytes | None) -> dict[str, bytes]:
    assert stream is not None
    with tarfile.open(fileobj=io.BytesIO(stream)) as tar:
        members = {member.name: tar.extractfile(member) for member in tar}
        return {name: content.read() for name, content in members.items() if content is not None}


def test_a_file_is_written_from_stdin_over_the_one_at_its_path() -> None:
    sandbox = FakeSessionSandbox()
    asyncio.run(write_home_file(sandbox, f"{ENGINE_HOME}/creds/ACME_KEY", b"\x00value\n", timeout_seconds=7))
    assert sandbox.execs == [
        ExecCall(
            argv=["sh", "-c", "mkdir -p /session/home/.tai42/creds && cat > /session/home/.tai42/creds/ACME_KEY"],
            cwd=None,
            env={},
            stdin=b"\x00value\n",
            timeout_seconds=7,
        )
    ]


def test_a_tree_is_one_tar_unpacked_in_its_directory() -> None:
    sandbox = FakeSessionSandbox()
    tree = {"hooks/on start.sh": b"echo hi\n", "README.md": b""}
    asyncio.run(write_home_tree(sandbox, f"{ENGINE_HOME}/plugins/notes", tree, timeout_seconds=7))
    [call] = sandbox.execs
    assert call.argv == [
        "sh",
        "-c",
        "mkdir -p /session/home/.tai42/plugins/notes && tar -x -C /session/home/.tai42/plugins/notes",
    ]
    assert (call.cwd, call.env, call.timeout_seconds) == (None, {}, 7)
    assert _unpacked(call.stdin) == tree


def test_a_path_with_a_shells_characters_stays_one_path() -> None:
    sandbox = FakeSessionSandbox()
    asyncio.run(write_home_file(sandbox, "/home/sandbox/a b/$c", b"", timeout_seconds=7))
    asyncio.run(write_home_tree(sandbox, "/home/sandbox/a;b", {}, timeout_seconds=7))
    assert [call.argv[2] for call in sandbox.execs] == [
        "mkdir -p '/home/sandbox/a b' && cat > '/home/sandbox/a b/$c'",
        "mkdir -p '/home/sandbox/a;b' && tar -x -C '/home/sandbox/a;b'",
    ]


def _run_here(call: ExecCall) -> ExecResult:
    done = subprocess.run(call.argv, input=call.stdin, capture_output=True, check=False, timeout=DEADLINE_SECONDS)
    return ExecResult(exit_code=done.returncode, stdout=done.stdout.decode(), stderr=done.stderr.decode())


def test_a_replaced_tree_is_unpacked_and_every_other_file_removed_in_one_exec(tmp_path: Path) -> None:
    sandbox = FakeSessionSandbox()
    sandbox.on_exec = _run_here
    directory = tmp_path / "a [home]*"

    def _replace(tree: dict[str, bytes]) -> dict[str, bytes]:
        asyncio.run(replace_home_tree(sandbox, str(directory), tree, timeout_seconds=7))
        return {str(path.relative_to(directory)): path.read_bytes() for path in directory.rglob("*") if path.is_file()}

    tree = {"KEY": b"\x00one\n", "key-files/KEY": b"two", "deep/er/KEY": b"four", "a?c": b"", "ab\\c": b""}
    assert _replace(tree) == tree
    (directory / "abc").write_bytes(b"a pattern's match")
    (directory / ".hidden").write_bytes(b"")
    (directory / "link").symlink_to(directory / "nowhere")
    changed = {"a?c": b"", "KEY": b"three"}
    assert _replace(changed) == changed
    assert not (directory / "link").is_symlink()
    assert _replace({}) == {}
    assert list(directory.iterdir()) == []
    assert len(sandbox.execs) == 3


def test_a_replaced_file_is_whole_at_its_path_for_a_reader_throughout(tmp_path: Path) -> None:
    sandbox = FakeSessionSandbox()
    sandbox.on_exec = _run_here
    directory = tmp_path / "creds"
    key = b"k" * 4096
    tree = {"key-files/KEY": key, "VARIABLE": b"value"}
    asyncio.run(replace_home_tree(sandbox, str(directory), tree, timeout_seconds=7))
    seen: list[bytes | None] = []
    replaced = threading.Event()

    def _read_while_replaced() -> None:
        while not replaced.is_set():
            try:
                seen.append((directory / "key-files" / "KEY").read_bytes())
            except FileNotFoundError:
                seen.append(None)

    reader = threading.Thread(target=_read_while_replaced)
    reader.start()
    try:
        for _ in range(50):
            asyncio.run(replace_home_tree(sandbox, str(directory), tree, timeout_seconds=7))
    finally:
        replaced.set()
        reader.join()
    assert seen
    assert {read for read in seen if read != key} == set()
    assert sorted(path.name for path in tmp_path.iterdir()) == ["creds"]
    assert sorted(path.name for path in directory.iterdir()) == ["VARIABLE", "key-files"]


def test_what_a_replace_cut_short_wrote_is_under_its_directory_until_the_next_removes_it(tmp_path: Path) -> None:
    sandbox = FakeSessionSandbox()
    directory = tmp_path / "creds"
    secret = b"acme-secret"
    asyncio.run(
        replace_home_tree(sandbox, str(directory), {"KEY": secret, "LARGE": b"x" * (4 << 20)}, timeout_seconds=7)
    )
    [call] = sandbox.execs
    assert call.stdin is not None
    # Ended as the sandbox ends an exec at its deadline: its process group killed, the unpack under way.
    process = subprocess.Popen(call.argv, stdin=subprocess.PIPE, start_new_session=True)
    assert process.stdin is not None
    process.stdin.write(call.stdin[:65536])
    process.stdin.flush()

    def _holding_the_secret() -> list[Path]:
        return [path for path in tmp_path.rglob("*") if path.is_file() and path.read_bytes() == secret]

    wait_until(_holding_the_secret)
    os.killpg(process.pid, signal.SIGKILL)
    process.wait()
    process.stdin.close()
    left = _holding_the_secret()
    assert left
    assert all(path.is_relative_to(directory) for path in left)

    sandbox.on_exec = _run_here
    asyncio.run(replace_home_tree(sandbox, str(directory), {"OTHER": b"value"}, timeout_seconds=7))
    assert [str(path.relative_to(tmp_path)) for path in sorted(tmp_path.rglob("*"))] == ["creds", "creds/OTHER"]


def test_a_trees_scripts_are_written_executable() -> None:
    sandbox = FakeSessionSandbox()
    tree = {"hooks/check": b"#!/bin/sh\n", "hooks/hooks.json": b"{}", "notes": b" #!/bin/sh\n"}
    asyncio.run(write_home_tree(sandbox, ENGINE_HOME, tree, timeout_seconds=7))
    with tarfile.open(fileobj=io.BytesIO(sandbox.execs[0].stdin or b"")) as tar:
        assert {member.name: member.mode for member in tar} == {
            "hooks/check": 0o755,
            "hooks/hooks.json": 0o644,
            "notes": 0o644,
        }


def test_a_trees_files_carry_the_time_of_their_write(monkeypatch: pytest.MonkeyPatch) -> None:
    sandbox = FakeSessionSandbox()
    monkeypatch.setattr(time, "time", lambda: 1_900_000_000.75)
    asyncio.run(write_home_tree(sandbox, ENGINE_HOME, {"a.py": b"", "b.py": b""}, timeout_seconds=7))
    with tarfile.open(fileobj=io.BytesIO(sandbox.execs[0].stdin or b"")) as tar:
        assert [member.mtime for member in tar] == [1_900_000_000, 1_900_000_000]


def test_the_engines_code_is_every_module_the_package_ships() -> None:
    sandbox = FakeSessionSandbox()
    asyncio.run(write_engine_code(sandbox, "/home/read", timeout_seconds=7))
    [call] = sandbox.execs
    assert call.argv == ["sh", "-c", "mkdir -p /home/read/.tai42/engine && tar -x -C /home/read/.tai42/engine"]
    assert call.timeout_seconds == 7
    written = _unpacked(call.stdin)
    assert "protocol.py" in written
    assert written == {module.name: module.read_bytes() for module in ENGINE_DIRECTORY.glob("*.py")}


def test_the_engines_code_leaves_out_what_is_no_module(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    engine = tmp_path / "engine"
    (engine / "__pycache__").mkdir(parents=True)
    (engine / "__pycache__" / "main.cpython-313.pyc").write_bytes(b"compiled")
    (engine / "folder.py").mkdir()
    (engine / "notes.txt").write_bytes(b"notes")
    (engine / "main.py").write_bytes(b"pass\n")
    monkeypatch.setattr(home, "files", lambda package: tmp_path)
    sandbox = FakeSessionSandbox()
    asyncio.run(write_engine_code(sandbox, SESSION_HOME, timeout_seconds=7))
    assert _unpacked(sandbox.execs[0].stdin) == {"main.py": b"pass\n"}


# Each write, beside the command its failure names.
WRITES: list[tuple[Callable[[FakeSessionSandbox], Coroutine[Any, Any, None]], str]] = [
    (
        lambda sandbox: run_session_command(sandbox, ["rm", "-r", "/home/sandbox/a b"], timeout_seconds=7),
        "rm -r '/home/sandbox/a b'",
    ),
    (
        lambda sandbox: write_home_file(sandbox, "/home/sandbox/d/f", b"x", timeout_seconds=7),
        "sh -c 'mkdir -p /home/sandbox/d && cat > /home/sandbox/d/f'",
    ),
    (
        lambda sandbox: write_home_tree(sandbox, "/home/sandbox/d", {"f": b"x"}, timeout_seconds=7),
        "sh -c 'mkdir -p /home/sandbox/d && tar -x -C /home/sandbox/d'",
    ),
    (
        lambda sandbox: write_engine_code(sandbox, SESSION_HOME, timeout_seconds=7),
        "sh -c 'mkdir -p /session/home/.tai42/engine && tar -x -C /session/home/.tai42/engine'",
    ),
]


@pytest.mark.parametrize(("write", "command"), WRITES)
def test_a_command_that_fails_raises_its_exit_and_its_stderr(
    write: Callable[[FakeSessionSandbox], Coroutine[Any, Any, None]], command: str
) -> None:
    sandbox = FakeSessionSandbox()
    sandbox.on_exec = lambda call: exited(2, "No space left on device\n")
    with pytest.raises(SessionCommandError) as raised:
        asyncio.run(write(sandbox))
    assert str(raised.value) == f"{command} failed (2): No space left on device"


@pytest.mark.parametrize("write", [write for write, _ in WRITES])
def test_the_sandboxs_own_failure_raises_as_it_is(
    write: Callable[[FakeSessionSandbox], Coroutine[Any, Any, None]],
) -> None:
    sandbox = FakeSessionSandbox()
    error = SandboxExecTimeoutError(timeout_seconds=7, stdout_len=0, stderr_len=0)

    def _past_its_deadline(call: ExecCall) -> ExecResult:
        raise error

    sandbox.on_exec = _past_its_deadline
    with pytest.raises(SandboxExecTimeoutError) as raised:
        asyncio.run(write(sandbox))
    assert raised.value is error


def test_the_sessions_home_is_the_home_its_exec_holds() -> None:
    sandbox = FakeSessionSandbox()
    sandbox.home = "/home/someone else"
    assert asyncio.run(read_session_home(sandbox, timeout_seconds=7)) == "/home/someone else"
    assert sandbox.home_reads == 1


@pytest.mark.parametrize("held", [None, ""])
def test_an_exec_that_holds_no_home_fails_with_that_cause(held: str | None) -> None:
    sandbox = FakeSessionSandbox()
    sandbox.home = held
    with pytest.raises(SessionCommandError, match=r"^the session's exec holds no HOME$"):
        asyncio.run(read_session_home(sandbox, timeout_seconds=7))


def test_a_session_command_runs_under_the_sessions_own_home() -> None:
    sandbox = FakeSessionSandbox()
    asyncio.run(run_session_command(sandbox, ["true"], timeout_seconds=7))
    [call] = sandbox.execs
    assert call.env == {}


def test_an_engine_command_runs_from_the_engine_home_under_the_home_read() -> None:
    sandbox = FakeSessionSandbox()
    asyncio.run(run_engine_command(sandbox, "/home/read", Command.SETTLE, timeout_seconds=7))
    [call] = sandbox.execs
    assert (call.cwd, call.env) == ("/home/read/.tai42", {WORKSPACE_VARIABLE: FakeSessionSandbox.root})
