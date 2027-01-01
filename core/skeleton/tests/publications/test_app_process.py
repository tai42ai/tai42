"""What is done inside an app's sandbox, over a provider whose commands run on this host."""

from __future__ import annotations

import io
import os
import socket
import tarfile
from collections.abc import AsyncIterator
from pathlib import Path

import httpcore
import pytest
from tai42_contract.sandbox import (
    PreparedEnvironment,
    PreparedEnvironmentRef,
    SandboxError,
    SandboxSession,
    SandboxSessionSpec,
)
from tai42_kit.process_existence import process_exists, process_group_exists
from tai42_kit.process_testing import process_is_gone
from tai42_kit.time_testing import poll_until

from tai42_skeleton.publications.app_lanes import read_start_output
from tai42_skeleton.publications.app_process import (
    START_PID_PATH,
    end_start,
    fill_folder,
    port_answers,
    run_start,
    start_is_running,
)

from .._fakes.host_run_sandbox import HostRunSandbox, host_run_sandbox

KEY = "publication-7"
ENVIRONMENT = PreparedEnvironment(image="app@sha256:" + "a" * 64, home_path="/home/sandbox")


@pytest.fixture
async def sandbox(
    monkeypatch: pytest.MonkeyPatch, ledger_redis: object, open_reach: None, tmp_path: Path
) -> AsyncIterator[HostRunSandbox]:
    async with host_run_sandbox(monkeypatch, tmp_path) as provider:
        yield provider


async def _brought_up(sandbox: HostRunSandbox) -> SandboxSession:
    await sandbox.prepare_environment(ENVIRONMENT)
    return await sandbox.create_session(
        SandboxSessionSpec(
            prepared_environment=PreparedEnvironmentRef(cache_key=ENVIRONMENT.cache_key),
            workspace_key=KEY,
            durability="persistent",
            home_path=ENVIRONMENT.home_path,
            ttl_seconds=1800,
        )
    )


@pytest.fixture
async def session(sandbox: HostRunSandbox) -> SandboxSession:
    return await _brought_up(sandbox)


@pytest.fixture
def workspace(sandbox: HostRunSandbox) -> Path:
    return sandbox.workspace_directory(KEY)


def _tar(**files: str) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, text in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(text)
            archive.addfile(member, io.BytesIO(text.encode()))
    return buffer.getvalue()


def _files(workspace: Path) -> dict[str, str]:
    return {str(path.relative_to(workspace)): path.read_text() for path in workspace.rglob("*") if path.is_file()}


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _server(port: int) -> str:
    return f"exec python3 -m http.server --bind 127.0.0.1 {port}"


def _group(workspace: Path) -> int:
    return int((workspace / START_PID_PATH).read_text())


async def _ended(session: SandboxSession) -> bool:
    return not await start_is_running(session)


async def test_the_first_fill_puts_the_version_s_files_in_its_folder(session: SandboxSession, workspace: Path) -> None:
    await fill_folder(session, "apps/site", _tar(page="one"), held_path=None)
    assert _files(workspace) == {"apps/site/page": "one"}


async def test_a_fill_replaces_the_folder_and_touches_nothing_beside_it(
    session: SandboxSession, workspace: Path
) -> None:
    await fill_folder(session, "site", _tar(page="one", old="one"), held_path=None)
    await session.put_file("site/written", b"by the app")
    await session.put_file("data/kept", b"by the app")

    await fill_folder(session, "site", _tar(page="two"), held_path="site")

    assert _files(workspace) == {"site/page": "two", "data/kept": "by the app"}


async def test_a_fill_from_another_folder_removes_the_held_one_and_what_stood_at_the_new_one(
    session: SandboxSession, workspace: Path
) -> None:
    await fill_folder(session, "site", _tar(page="one"), held_path=None)
    await session.put_file("-new site/stray", b"by the app")

    await fill_folder(session, "-new site", _tar(page="two"), held_path="site")

    assert _files(workspace) == {"-new site/page": "two"}


async def test_a_folder_that_cannot_be_removed_is_an_error_and_nothing_is_filled(
    session: SandboxSession, workspace: Path
) -> None:
    await fill_folder(session, "site", _tar(page="one"), held_path=None)
    with pytest.raises(SandboxError, match="the app's folder could not be removed: rm: "):
        await fill_folder(session, "site", _tar(page="two"), held_path=".")
    assert "site/page" not in _files(workspace)


async def test_a_start_runs_in_its_folder_as_a_group_of_its_own_and_outlives_its_command(
    session: SandboxSession, workspace: Path
) -> None:
    await fill_folder(session, "site", _tar(page="one"), held_path=None)

    await run_start(session, "site", 'pwd; echo "it\'s $HOME" >&2; sleep 600 & wait')

    group = _group(workspace)
    assert group != os.getpgrp()
    assert process_group_exists(group)
    assert await start_is_running(session)
    said = f"{workspace}/site\nit's /home/sandbox\n"
    await poll_until(lambda: (workspace / ".tai42/start.log").read_text() == said)


async def test_a_start_that_ended_is_not_running_and_the_next_one_s_output_follows_its_own(
    session: SandboxSession,
) -> None:
    await session.put_file("site/page", b"one")
    await run_start(session, "site", "echo first; exit 3")
    await poll_until(lambda: _ended(session))
    await run_start(session, "site", "echo second")
    await poll_until(lambda: _ended(session))
    assert await read_start_output(session) == "first\nsecond\n"


async def test_the_end_ends_every_process_of_the_start_s_group(session: SandboxSession, workspace: Path) -> None:
    await session.put_file("site/page", b"one")
    await run_start(session, "site", "trap '' TERM; sleep 600 & echo $! > child; wait")
    child = workspace / "site/child"
    await poll_until(lambda: child.exists() and child.read_text() != "")

    await end_start(session)

    assert not process_exists(int(child.read_text()))
    assert not process_group_exists(_group(workspace))
    assert not await start_is_running(session)
    await end_start(session)


async def test_a_sandbox_no_start_was_run_in_has_none_running_and_none_to_end(session: SandboxSession) -> None:
    assert not await start_is_running(session)
    await end_start(session)


async def test_a_start_that_cannot_be_recorded_or_logged_is_an_error(session: SandboxSession, workspace: Path) -> None:
    await session.put_file("site/page", b"one")
    (workspace / ".tai42/start.log").mkdir(parents=True)
    with pytest.raises(SandboxError, match=r"the app's start command could not be run: .*start\.log"):
        await run_start(session, "site", "touch ran")

    (workspace / ".tai42/start.log").rmdir()
    (workspace / START_PID_PATH).unlink()
    (workspace / START_PID_PATH).mkdir()
    with pytest.raises(SandboxError, match=r"the app's start command could not be run: .*start\.pid"):
        await run_start(session, "site", "touch ran")
    with pytest.raises(SandboxError, match="the app's start could not be looked at"):
        await start_is_running(session)
    with pytest.raises(SandboxError, match="the app's start could not be ended"):
        await end_start(session)
    assert not (workspace / "site/ran").exists()


async def test_the_port_answers_once_the_start_listens_and_no_more_once_it_ended(session: SandboxSession) -> None:
    await session.put_file("site/page", b"one")
    port = _free_port()
    assert not await port_answers(session, port)

    await run_start(session, "site", _server(port))
    await poll_until(lambda: port_answers(session, port))

    await end_start(session)
    assert not await port_answers(session, port)


async def test_a_relay_that_cannot_run_is_no_closed_port(
    session: SandboxSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A PATH with the shell's own tools and no python3.
    for tool in ("sh", "dd"):
        found = next(Path(place, tool) for place in os.environ["PATH"].split(":") if Path(place, tool).exists())
        (tmp_path / "bin").mkdir(exist_ok=True)
        (tmp_path / "bin" / tool).symlink_to(found)
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    with pytest.raises(httpcore.ConnectError, match="python3"):
        await port_answers(session, _free_port())


async def test_a_sleep_ends_the_start_and_keeps_the_workspace(sandbox: HostRunSandbox, workspace: Path) -> None:
    session = await _brought_up(sandbox)
    await fill_folder(session, "site", _tar(page="one"), held_path=None)
    # One process of the start leaves its group.
    await run_start(session, "site", "setsid sleep 600 & echo $! > left; sleep 600")
    left = workspace / "site/left"
    await poll_until(lambda: left.exists() and left.read_text() != "")

    await sandbox.sleep_session(session.id)

    assert await process_is_gone(int(left.read_text()))
    await poll_until(lambda: not process_group_exists(_group(workspace)))
    woken = await _brought_up(sandbox)
    assert woken.id == session.id
    assert await woken.get_file("site/page") == b"one"
