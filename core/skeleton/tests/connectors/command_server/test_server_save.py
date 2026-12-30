"""A server's save: its files prepared in a directory of its own, which goes with it, its tools listed as a start's."""

from __future__ import annotations

import asyncio
import logging
import posixpath
import re
from typing import Any

import pytest
from tai42_contract.connectors.providers import LaunchPrepare
from tai42_contract.sandbox import ExecResult
from tai42_kit.time_testing import park_until, poll_until

from tai42_skeleton.connectors.command_server import server_save
from tai42_skeleton.connectors.command_server.asking import CommandServer
from tai42_skeleton.connectors.command_server.doors import call_command_server
from tai42_skeleton.connectors.command_server.server_save import SaveStepFailedError, prepare_and_list
from tai42_skeleton.connectors.command_server.session_identity import command_workspace_key

from ._servers import answered, command_server, owner_asking
from .conftest import CommandSandbox, RecordingSession

pytestmark = pytest.mark.usefixtures("deployment")

_KEY = command_workspace_key("carol", "default")
_SERVER_DIRECTORY = f"/ws/{_KEY}/mcp-command/acme"
_BUSY = ExecResult(exit_code=1, stdout="", stderr="busy\n")


def _left(runtime: RecordingSession) -> list[str]:
    """The files of the workspace under the types' directories."""
    return [path for path in runtime.files if "/mcp-command/" in path]


def _prepared_server() -> CommandServer:
    """The server ``acme`` run with its file and the one its ``prepare`` writes."""
    prepare = LaunchPrepare(command=["prepare", "lock.txt", "locked"], keeps=["lock.txt"])
    return command_server("acme", "lock.txt", "run.py", files={"run.py": "print()"}, prepare=prepare)


async def test_a_save_answers_the_prepared_files_and_the_tools_and_leaves_the_places_alone(
    provider: CommandSandbox,
) -> None:
    saved = await prepare_and_list(_prepared_server())
    assert saved.prepared == {"lock.txt": "locked"}
    assert [tool.name for tool in saved.tools] == ["where"]
    runtime = provider.runtime_of(_KEY)
    (directory,) = runtime.started_in
    assert re.fullmatch(rf"{_SERVER_DIRECTORY}\.[0-9a-f]{{32}}", directory)
    assert runtime.written[0] == f"{directory}/run.py"
    [argv] = runtime.started_with
    kept, given = argv[-2:]
    assert re.fullmatch(rf"{_SERVER_DIRECTORY}\.prepared-[0-9a-f]{{64}}/lock\.txt", kept)
    assert re.fullmatch(rf"{_SERVER_DIRECTORY}\.files-[0-9a-f]{{64}}/run\.py", given)
    assert not runtime.processes[0].running
    assert {path: runtime.files[path] for path in _left(runtime)} == {kept: b"locked", given: b"print()"}
    # The directory is emptied of the prepare before the listing's process has it, and goes with the save.
    own = posixpath.relpath(directory, f"/ws/{_KEY}")
    make, remove = ["mkdir", "-p", own], ["rm", "-rf", own]
    assert [cmd for cmd in runtime.ran if cmd[-1] == own] == [make, remove, make, remove]
    assert runtime.ran[1:4] == [["prepare", "lock.txt", "locked"], remove, make]


async def test_a_save_lists_from_the_places_a_start_then_runs_from(provider: CommandSandbox) -> None:
    server = _prepared_server()
    saved = await prepare_and_list(server)
    runtime = provider.runtime_of(_KEY)
    runtime.ran.clear()
    await call_command_server(owner_asking(server, prepared=saved.prepared), "where", {})
    at_the_save, at_the_start = runtime.started_with
    assert at_the_start == at_the_save
    assert runtime.ran == [["mkdir", "-p", "mcp-command/acme"]]


async def test_a_save_leaves_the_standing_server_s_process_and_files(provider: CommandSandbox) -> None:
    asking = owner_asking(command_server(files={"run.py": "standing"}))
    standing = answered(await call_command_server(asking, "where", {}))["pid"]
    runtime = provider.runtime_of(_KEY)
    [standing_file] = _left(runtime)
    await prepare_and_list(command_server(files={"run.py": "new"}))
    assert answered(await call_command_server(asking, "where", {}))["pid"] == standing
    left = _left(runtime)
    assert all(path.startswith(f"{_SERVER_DIRECTORY}.files-") for path in left)
    assert {path: runtime.files[path] for path in left} == {standing_file: b"standing", left[-1]: b"new"}


@pytest.mark.parametrize(
    ("prepare", "arguments", "text", "placed"),
    [
        (LaunchPrepare(command=["refuse", "no such module"]), (), "refuse 'no such module' exited with status 2: ", []),
        (LaunchPrepare(command=["prepare", "a", "b"], keeps=["lock.txt"]), (), "prepare a b wrote no lock.txt", []),
        (None, ("exit-at-once",), "Connection closed", [b"print()"]),
    ],
)
async def test_the_first_step_that_fails_is_told_and_the_directory_goes(
    provider: CommandSandbox,
    prepare: LaunchPrepare | None,
    arguments: tuple[str, ...],
    text: str,
    placed: list[bytes],
) -> None:
    with pytest.raises(SaveStepFailedError) as failed:
        await prepare_and_list(command_server("acme", *arguments, files={"run.py": "print()"}, prepare=prepare))
    assert str(failed.value).startswith(text)
    runtime = provider.runtime_of(_KEY)
    assert runtime.written
    left = _left(runtime)
    assert all(path.startswith(f"{_SERVER_DIRECTORY}.files-") for path in left)
    assert [runtime.files[path] for path in left] == placed


async def test_a_session_that_is_refused_fails_the_save_with_the_refusal(provider: CommandSandbox) -> None:
    with pytest.raises(SaveStepFailedError, match=r"^sandbox profile off is disabled$"):
        await prepare_and_list(command_server(profile="off"))
    assert provider.created_keys == []


async def test_a_save_past_the_start_budget_fails_and_leaves_nothing(
    provider: CommandSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def never(*_: Any) -> Any:
        await asyncio.Event().wait()

    monkeypatch.setattr(server_save, "_list", never)
    monkeypatch.setattr(server_save, "start_lifetime", lambda _server: 1.0)
    with pytest.raises(SaveStepFailedError, match=r"did not start within the start budget 1\.0s"):
        await prepare_and_list(command_server(files={"run.py": "print()"}))
    assert _left(provider.runtime_of(_KEY)) == []


async def test_a_save_runs_to_its_end_whatever_its_caller_does(
    provider: CommandSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    listing, may_end = asyncio.Event(), asyncio.Event()
    put_in_place = server_save.put_in_place

    async def held(*args: Any, **kwargs: Any) -> list[str]:
        arguments = await put_in_place(*args, **kwargs)
        listing.set()
        await park_until(may_end)
        return arguments

    monkeypatch.setattr(server_save, "put_in_place", held)
    save = asyncio.create_task(prepare_and_list(command_server(files={"run.py": "print()"})))
    await park_until(listing)
    save.cancel()
    with pytest.raises(asyncio.CancelledError):
        await save
    runtime = provider.runtime_of(_KEY)
    assert runtime.started_in == []
    may_end.set()
    await poll_until(lambda: runtime.ran[-1][0] == "rm")
    [directory] = runtime.started_in
    assert runtime.ran[-1] == ["rm", "-rf", posixpath.relpath(directory, f"/ws/{_KEY}")]
    assert not runtime.processes[0].running


async def test_a_directory_that_cannot_be_removed_is_logged_and_the_save_stands(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    list_tools = server_save._list

    async def busy_once_listed(*args: Any) -> Any:
        tools = await list_tools(*args)
        monkeypatch.setattr(RecordingSession, "rm_result", _BUSY)
        return tools

    monkeypatch.setattr(server_save, "_list", busy_once_listed)
    with caplog.at_level(logging.WARNING, logger=server_save.__name__):
        saved = await prepare_and_list(command_server())
    assert [tool.name for tool in saved.tools] == ["where"]
    assert any("was not removed: busy" in message for message in caplog.messages)


async def test_a_directory_that_cannot_be_emptied_fails_the_save(
    provider: CommandSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(RecordingSession, "rm_result", _BUSY)
    with pytest.raises(
        SaveStepFailedError, match=r"^the directory mcp-command/acme\.[0-9a-f]{32} was not removed: busy$"
    ):
        await prepare_and_list(command_server())
    assert provider.runtime_of(_KEY).started_in == []
