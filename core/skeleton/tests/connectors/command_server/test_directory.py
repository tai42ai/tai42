"""A server's directory and the places beside it: each made whole once, by one rename, and never written again."""

from __future__ import annotations

import posixpath
import re

import pytest
from tai42_contract.sandbox import ExecResult, SandboxError, SandboxSession, SandboxSessionSpec

from tai42_skeleton.connectors.command_server.directory import (
    fill_directory,
    place_files,
    placed_arguments,
    server_directory,
)

from .conftest import CommandSandbox, RecordingSession

_DIRECTORY = server_directory("mcp-command", "notes_1a2b3c4d")


@pytest.fixture
async def session(provider: CommandSandbox) -> SandboxSession:
    return await provider.create_session(
        SandboxSessionSpec(
            image="mcp@sha256:" + "a" * 64,
            workspace_key="connectors-0123456789abcdef",
            durability="persistent",
            home_path="/home/sandbox",
            ttl_seconds=1800,
        )
    )


@pytest.fixture
def runtime(provider: CommandSandbox, session: SandboxSession) -> RecordingSession:
    (runtime,) = provider.sessions.values()
    assert isinstance(runtime, RecordingSession)
    return runtime


async def test_the_directory_is_the_type_s_and_the_connector_s() -> None:
    assert _DIRECTORY == "mcp-command/notes_1a2b3c4d"


async def test_a_server_with_no_files_gets_its_directory(session: SandboxSession, runtime: RecordingSession) -> None:
    await fill_directory(session, _DIRECTORY, {}, timeout_seconds=5)
    assert runtime.ran == [["mkdir", "-p", _DIRECTORY]]
    assert runtime.written == []


async def test_a_directory_s_files_lie_by_their_path_there(session: SandboxSession) -> None:
    await fill_directory(session, _DIRECTORY, {"main.py": "one", "lib/a.py": "é"}, timeout_seconds=5)
    assert await session.get_file(f"{_DIRECTORY}/main.py") == b"one"
    assert await session.get_file(f"{_DIRECTORY}/lib/a.py") == "é".encode()


async def test_a_directory_that_cannot_be_made_fails(
    session: SandboxSession, runtime: RecordingSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runtime, "mkdir_result", ExecResult(exit_code=1, stdout="", stderr="no space left\n"))
    with pytest.raises(SandboxError, match=r"could not be made: no space left$"):
        await fill_directory(session, _DIRECTORY, {"main.py": "one"}, timeout_seconds=5)
    assert runtime.written == []


async def _placed(session: SandboxSession, files: dict[str, str]) -> dict[str, str]:
    return await place_files(session, _DIRECTORY, "files", files, timeout_seconds=5)


def _held(runtime: RecordingSession) -> dict[str, bytes]:
    """The files under the directory and the places beside it, by their absolute path."""
    directory = f"{runtime.workspace_path}/{_DIRECTORY}"
    return {path: held for path, held in runtime.files.items() if path.startswith((f"{directory}/", f"{directory}."))}


async def test_a_place_lies_beside_the_directory_and_an_argument_names_it_by_its_absolute_path(
    session: SandboxSession, runtime: RecordingSession
) -> None:
    placed = await _placed(session, {"main.py": "one"})
    [path] = [path for path in runtime.files if path.endswith("/main.py")]
    place = posixpath.dirname(path)
    directory = f"{runtime.workspace_path}/{_DIRECTORY}"
    assert re.fullmatch(rf"{re.escape(directory)}\.files-[0-9a-f]{{64}}", place)
    assert placed_arguments(["main.py"], placed) == [f"{place}/main.py"]


async def test_a_place_is_filled_beside_and_renamed_once(session: SandboxSession, runtime: RecordingSession) -> None:
    files = {"main.py": "one", "lib/a.py": "two"}
    placed = await _placed(session, files)
    held_at = placed["main.py"].removesuffix("/main.py")
    place = posixpath.relpath(held_at, runtime.workspace_path)
    assert placed == {"main.py": f"{held_at}/main.py", "lib/a.py": f"{held_at}/lib/a.py"}
    assert _held(runtime) == {f"{held_at}/main.py": b"one", f"{held_at}/lib/a.py": b"two"}
    [made, moved] = runtime.ran
    filled = made[-1]
    assert filled.startswith(f"{place}.")
    assert (made, moved) == (["mkdir", "-p", filled], ["mv", "-T", filled, place])
    assert all(path.startswith(f"{runtime.workspace_path}/{filled}/") for path in runtime.written)

    runtime.ran.clear()
    runtime.written.clear()
    assert await _placed(session, files) == placed
    assert (runtime.ran, runtime.written) == ([], [])


async def test_another_set_has_another_place_and_leaves_the_first(
    session: SandboxSession, runtime: RecordingSession
) -> None:
    first = (await _placed(session, {"main.py": "one"}))["main.py"]
    second = (await _placed(session, {"main.py": "two"}))["main.py"]
    assert _held(runtime) == {first: b"one", second: b"two"}


async def test_no_files_have_no_place(session: SandboxSession, runtime: RecordingSession) -> None:
    assert await _placed(session, {}) == {}
    assert runtime.ran == []


async def test_a_place_another_start_made_first_is_used(
    session: SandboxSession, runtime: RecordingSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    rename = runtime._rename

    def made_first(source: str, target: str) -> ExecResult:
        runtime.files[f"{target}/main.py"] = b"one"
        return rename(source, target)

    monkeypatch.setattr(runtime, "_rename", made_first)
    placed = await _placed(session, {"main.py": "one"})
    assert _held(runtime) == {placed["main.py"]: b"one"}


async def test_a_place_that_cannot_be_made_fails(
    session: SandboxSession, runtime: RecordingSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    refused = ExecResult(exit_code=1, stdout="", stderr="mv: no space left\n")
    monkeypatch.setattr(runtime, "_rename", lambda *_: refused)
    with pytest.raises(SandboxError, match=r"could not be made: mv: no space left$"):
        await _placed(session, {"main.py": "one"})


def test_an_argument_that_names_a_placed_file_is_its_path() -> None:
    placed = {"main.py": "/ws/notes.files-1/main.py"}
    arguments = placed_arguments(["run", "main.py", "x/main.py"], placed)
    assert arguments == ["run", "/ws/notes.files-1/main.py", "x/main.py"]
