"""The compute directories of the host: their making, their holder's record, their one reading and their end."""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from tai42_contract.sandbox import SandboxError
from tai42_kit.sandbox import (
    ClaimLostError,
    ComputeHolder,
    ComputeMarkers,
    ComputeState,
    EnvironmentMarkers,
    ListedCompute,
    ListedEnvironment,
    ProviderRef,
    write_compute_record,
)
from tai42_kit.sandbox.closed_directory_testing import make_unwritable_directory
from tai42_kit.sandbox.conformance_harness import no_claim_to_lose
from tai42_kit.sandbox.host_compute_record import RECORD_NAME, current_boot_id
from tai42_kit.time_testing import WAIT_TIMEOUT_S, in_virtual_time, wait_reached

from tai42_sandbox_local import computes as computes_module
from tai42_sandbox_local.computes import HostComputes, RecordedHolder, end_compute, record_holder

_OTHER_BOOT = "00000000-0000-0000-0000-000000000000"
_CACHE_KEY = "sha256:" + "ab" * 32


def _session(key: str = "ws") -> ComputeMarkers:
    return ComputeMarkers(
        workspace_key=key, row_id=f"sbx-{key}", durability="ephemeral", network="egress", way_hosts=("192.0.2.1",)
    )


@pytest.fixture
def computes(tmp_path: Path) -> HostComputes:
    return HostComputes(tmp_path)


type SpawnHolder = Callable[[], subprocess.Popen[bytes]]


@pytest.fixture
def spawn_holder() -> Iterator[SpawnHolder]:
    """Start a process that stands for a namespace holder; each is ended with the test."""
    started: list[subprocess.Popen[bytes]] = []

    def _spawn() -> subprocess.Popen[bytes]:
        started.append(subprocess.Popen(["sleep", "120"]))
        return started[-1]

    yield _spawn
    for process in started:
        process.kill()
        process.wait(WAIT_TIMEOUT_S)


def _ended(process: subprocess.Popen[bytes]) -> bool:
    return process.poll() == -signal.SIGKILL


def _end(process: subprocess.Popen[bytes]) -> None:
    process.kill()
    process.wait(WAIT_TIMEOUT_S)


async def _held(
    computes: HostComputes,
    process: subprocess.Popen[bytes],
    markers: ComputeMarkers | EnvironmentMarkers | None = None,
) -> tuple[Path, ProviderRef]:
    markers = markers or _session()
    directory = await computes.make(markers)
    return directory, await record_holder(directory, markers, ComputeHolder.of_process(process.pid))


def _rewrite_record(directory: Path, **fields: object) -> None:
    """Change fields of a standing record as another boot or another process would have written them."""
    path = directory / RECORD_NAME
    path.write_text(json.dumps(json.loads(path.read_text()) | fields))


def _unrecorded(root: Path, name: str, *, parent: str = ".tai-sandbox") -> Path:
    directory = root / parent / name
    directory.mkdir(parents=True)
    (directory / "compute.json.staged").write_text("{")
    return directory


@contextlib.contextmanager
def _lock_held_elsewhere(root: Path) -> Iterator[Callable[[], None]]:
    """The host's lock held through a descriptor of its own, as another worker holds it; yields its release."""
    path = root / ".tai-sandbox" / "lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield lambda: fcntl.flock(handle, fcntl.LOCK_UN)


def _lock_is_free(root: Path) -> bool:
    with (root / ".tai-sandbox" / "lock").open("w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True


# -- the making -------------------------------------------------------------------


async def test_a_session_s_directory_is_named_from_its_key_and_recorded_not_yet_held(
    tmp_path: Path, computes: HostComputes
) -> None:
    directory = await computes.make(_session())

    assert directory.parent == tmp_path / ".tai-sandbox"
    assert re.fullmatch(r"ws\.[0-9a-f]{8}", directory.name)
    [compute] = await computes.sessions()
    assert compute.directory == directory
    assert compute.state is ComputeState.NOT_YET_HELD
    assert compute.record.markers == _session()
    assert compute.record.boot_id == current_boot_id()
    assert compute.record.fields == {}
    assert compute.listed_object == ListedCompute(
        workspace_key="ws", durability="ephemeral", row_id="sbx-ws", provider_ref={"dir": str(directory)}
    )
    assert await computes.preparations() == []
    assert _lock_is_free(tmp_path)


async def test_a_preparation_s_directory_lists_as_its_environment_apart_from_the_sessions(
    tmp_path: Path, computes: HostComputes
) -> None:
    directory = await computes.make(EnvironmentMarkers(cache_key=_CACHE_KEY))

    assert directory.parent == tmp_path / ".tai-prepare"
    assert directory.name.rpartition(".")[0] == _CACHE_KEY
    assert [compute.listed_object for compute in await computes.preparations()] == [
        ListedEnvironment(cache_key=_CACHE_KEY)
    ]
    assert await computes.sessions() == []


async def test_a_root_read_through_a_link_gives_the_one_name(tmp_path: Path) -> None:
    (tmp_path / "root").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "root")

    directory = await HostComputes(tmp_path / "link").make(_session())

    assert directory.parent == tmp_path / "root" / ".tai-sandbox"


async def test_a_root_that_cannot_be_written_fails_the_make(tmp_path: Path) -> None:
    (tmp_path / "file").write_text("")

    with pytest.raises(SandboxError, match=r"the host's lock .* cannot be opened"):
        await HostComputes(tmp_path / "file").make(_session())


async def test_a_parent_that_cannot_be_made_fails_the_make(tmp_path: Path, computes: HostComputes) -> None:
    (tmp_path / ".tai-prepare").write_text("")

    with pytest.raises(SandboxError, match=f"a compute directory of the key {_CACHE_KEY} cannot be made"):
        await computes.make(EnvironmentMarkers(cache_key=_CACHE_KEY))
    assert _lock_is_free(tmp_path)


@pytest.mark.parametrize("failure", [SandboxError("no space"), asyncio.CancelledError()], ids=["error", "cancelled"])
async def test_a_make_whose_record_is_not_written_leaves_no_directory(
    tmp_path: Path, computes: HostComputes, monkeypatch: pytest.MonkeyPatch, failure: BaseException
) -> None:
    async def fail(*_args: object, **_kwargs: object) -> None:
        raise failure

    monkeypatch.setattr(computes_module, "write_compute_record", fail)

    with pytest.raises(type(failure)) as raised:
        await computes.make(_session())
    assert raised.value is failure
    assert [entry.name for entry in (tmp_path / ".tai-sandbox").iterdir()] == ["lock"]
    assert _lock_is_free(tmp_path)


async def test_a_failed_make_whose_directory_cannot_be_removed_says_so(
    computes: HostComputes, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fail(*_args: object, **_kwargs: object) -> None:
        raise SandboxError("no space")

    def refuse(_path: Path) -> None:
        raise PermissionError("refused")

    monkeypatch.setattr(computes_module, "write_compute_record", fail)
    monkeypatch.setattr(shutil, "rmtree", refuse)

    with pytest.raises(SandboxError, match="no space") as raised:
        await computes.make(_session())
    [note] = raised.value.__notes__
    assert "could not be removed: refused" in note


# -- the host's lock ----------------------------------------------------------------


async def test_a_make_waits_for_the_host_s_lock(tmp_path: Path, computes: HostComputes) -> None:
    with _lock_held_elsewhere(tmp_path) as release:
        making = asyncio.create_task(computes.make(_session()))
        await asyncio.sleep(0)
        assert [entry.name for entry in (tmp_path / ".tai-sandbox").iterdir()] == ["lock"]
        release()
        assert (await making).is_dir()


async def test_the_lock_is_released_by_a_body_that_raises(tmp_path: Path, computes: HostComputes) -> None:
    async def fail_inside() -> None:
        async with computes.lock():
            assert not _lock_is_free(tmp_path)
            raise ValueError("inside")

    with pytest.raises(ValueError, match="inside"):
        await fail_inside()
    assert _lock_is_free(tmp_path)


async def test_a_cancelled_wait_on_the_lock_takes_nothing(tmp_path: Path, computes: HostComputes) -> None:
    with _lock_held_elsewhere(tmp_path) as release:
        making = asyncio.create_task(computes.make(_session()))
        await asyncio.sleep(0)
        making.cancel()
        with pytest.raises(asyncio.CancelledError):
            await making
        release()
        assert _lock_is_free(tmp_path)
    assert await computes.sessions() == []


async def test_the_lock_of_a_process_that_died_is_free(tmp_path: Path, computes: HostComputes) -> None:
    path = tmp_path / ".tai-sandbox" / "lock"
    path.parent.mkdir()
    other = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import fcntl, sys, time; handle = open(sys.argv[1], 'w'); "
            "fcntl.flock(handle, fcntl.LOCK_EX); print('locked', flush=True); time.sleep(120)",
            str(path),
        ],
        stdout=subprocess.PIPE,
    )
    assert other.stdout is not None
    try:
        assert other.stdout.readline() == b"locked\n"
        assert not _lock_is_free(tmp_path)
    finally:
        _end(other)
        other.stdout.close()

    assert (await computes.make(_session())).is_dir()


async def test_a_lock_that_cannot_be_taken_raises(computes: HostComputes, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(_fd: int, _operation: int) -> None:
        raise OSError("no locks available")

    monkeypatch.setattr(fcntl, "flock", refuse)

    with pytest.raises(SandboxError, match="cannot be taken: no locks available"):
        async with computes.lock():
            pytest.fail("the lock was not taken")


# -- the holder's record ------------------------------------------------------------


async def test_a_recorded_holder_makes_the_compute_held(computes: HostComputes, spawn_holder: SpawnHolder) -> None:
    process = spawn_holder()
    directory, ref = await _held(computes, process)

    assert ref == {
        "dir": str(directory),
        "holder_pid": process.pid,
        "holder_start": ComputeHolder.of_process(process.pid).start_time,
        "boot_id": current_boot_id(),
    }
    [compute] = await computes.sessions()
    assert compute.state is ComputeState.HELD
    assert compute.provider_ref == ref
    assert compute.record.markers == _session()


async def test_a_held_preparation_lists_as_its_environment(computes: HostComputes, spawn_holder: SpawnHolder) -> None:
    _, ref = await _held(computes, spawn_holder(), EnvironmentMarkers(cache_key=_CACHE_KEY))

    [compute] = await computes.preparations()
    assert compute.state is ComputeState.HELD
    assert compute.provider_ref == ref
    assert compute.listed_object == ListedEnvironment(cache_key=_CACHE_KEY)


async def test_a_ref_s_holder_stands_until_its_process_ends(computes: HostComputes, spawn_holder: SpawnHolder) -> None:
    process = spawn_holder()
    _, ref = await _held(computes, process)

    holder = RecordedHolder.of_ref(ref)
    assert holder is not None
    assert holder.process.pid == process.pid
    assert holder.stands()
    _end(process)
    assert not holder.stands()


@pytest.mark.parametrize("change", ["start", "boot"])
def test_another_process_under_the_holder_s_pid_is_not_the_holder(change: str) -> None:
    own = ComputeHolder.of_process(os.getpid())
    ref: ProviderRef = {"dir": "/c", "holder_pid": own.pid, "holder_start": own.start_time, "boot_id": _OTHER_BOOT}
    if change == "start":
        ref |= {"holder_start": own.start_time - 1, "boot_id": current_boot_id()}

    holder = RecordedHolder.of_ref(ref)

    assert holder is not None
    assert not holder.stands()


def test_a_ref_of_a_compute_not_yet_held_names_no_holder() -> None:
    assert RecordedHolder.of_ref({"dir": "/c"}) is None


@pytest.mark.parametrize("missing", ["holder_pid", "holder_start", "boot_id"])
def test_a_ref_that_names_a_part_of_a_holder_raises(missing: str) -> None:
    ref: ProviderRef = {"dir": "/c", "holder_pid": 2, "holder_start": 1, "boot_id": "b"}
    del ref[missing]

    with pytest.raises(SandboxError, match="names no whole holder"):
        RecordedHolder.of_ref(ref)


# -- the reading --------------------------------------------------------------------


async def test_a_root_nothing_was_made_in_reads_empty_and_stays_untouched(tmp_path: Path) -> None:
    computes = HostComputes(tmp_path)

    assert await computes.sessions() == []
    assert await computes.preparations() == []
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    ("parent", "key"), [(".tai-sandbox", "ws"), (".tai-prepare", _CACHE_KEY)], ids=["session", "preparation"]
)
async def test_a_directory_whose_creator_stopped_before_its_record_is_removed(
    tmp_path: Path, computes: HostComputes, caplog: pytest.LogCaptureFixture, parent: str, key: str
) -> None:
    directory = _unrecorded(tmp_path, f"{key}.0a1b2c3d", parent=parent)

    with caplog.at_level(logging.WARNING, logger="tai42_sandbox_local.computes"):
        read = await (computes.sessions() if parent == ".tai-sandbox" else computes.preparations())

    assert read == []
    assert not directory.exists()
    assert caplog.messages == [f"removed the compute directory {directory} of the key {key}: it has no record"]


async def test_a_directory_whose_creator_is_inside_its_hold_is_left_and_read_once_recorded(
    tmp_path: Path, computes: HostComputes, caplog: pytest.LogCaptureFixture
) -> None:
    with _lock_held_elsewhere(tmp_path) as release:
        directory = _unrecorded(tmp_path, "ws.0a1b2c3d")
        reading = asyncio.create_task(computes.sessions())
        await asyncio.sleep(0)
        assert directory.is_dir()
        await write_compute_record(directory, markers=_session(), holder=None)
        release()
        [compute] = await reading

    assert compute.directory == directory
    assert compute.state is ComputeState.NOT_YET_HELD
    assert caplog.messages == []


async def test_an_unrecorded_directory_another_worker_removed_meanwhile_is_the_removal_done(
    tmp_path: Path, computes: HostComputes, caplog: pytest.LogCaptureFixture
) -> None:
    with _lock_held_elsewhere(tmp_path) as release:
        directory = _unrecorded(tmp_path, "ws.0a1b2c3d")
        reading = asyncio.create_task(computes.sessions())
        await asyncio.sleep(0)
        shutil.rmtree(directory)
        release()
        assert await reading == []

    assert caplog.messages == []


async def test_an_unrecorded_directory_that_cannot_be_removed_fails_the_reading(
    tmp_path: Path, computes: HostComputes, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = _unrecorded(tmp_path, "ws.0a1b2c3d")

    def refuse(_path: Path) -> None:
        raise PermissionError("refused")

    monkeypatch.setattr(shutil, "rmtree", refuse)

    with pytest.raises(SandboxError, match=f"{directory} cannot be removed: refused"):
        await computes.sessions()
    assert _lock_is_free(tmp_path)


async def test_a_record_that_cannot_be_looked_for_fails_the_reading_and_removes_nothing(
    computes: HostComputes, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = await computes.make(_session())
    real_stat = os.stat

    def refuse(path: object, *args: object, **kwargs: object) -> os.stat_result:
        if path == directory / RECORD_NAME:
            raise PermissionError("refused")
        return real_stat(path, *args, **kwargs)  # pyright: ignore[reportArgumentType, reportCallIssue]

    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", refuse)
        with pytest.raises(SandboxError, match="cannot be read: refused"):
            await computes.sessions()
    assert (directory / RECORD_NAME).is_file()


async def test_a_record_that_is_none_fails_the_reading(computes: HostComputes) -> None:
    directory = await computes.make(_session())
    (directory / RECORD_NAME).write_text("{")

    with pytest.raises(SandboxError, match="holds no compute record"):
        await computes.sessions()
    assert directory.is_dir()


async def test_two_readings_over_one_dead_holder_remove_it_once(
    tmp_path: Path, computes: HostComputes, spawn_holder: SpawnHolder, caplog: pytest.LogCaptureFixture
) -> None:
    process = spawn_holder()
    directory, _ = await _held(computes, process)
    (directory / "scratch").mkdir()
    (directory / "scratch" / "kept").write_text("x")
    _end(process)

    with caplog.at_level(logging.WARNING):
        assert await asyncio.gather(computes.sessions(), HostComputes(tmp_path).sessions()) == [[], []]

    assert not directory.exists()
    [message] = caplog.messages
    assert "workspace ws" in message
    assert "no longer runs" in message


def _unwritable_in_scratch(directory: Path) -> None:
    """Leave in the session's scratch home what a module cache leaves: a directory its owner cannot write."""
    make_unwritable_directory(directory / "scratch" / "home" / "go" / "pkg" / "mod" / "m@v1")


async def test_a_dead_compute_whose_scratch_holds_a_directory_its_owner_cannot_write_is_removed_by_the_reading(
    computes: HostComputes, spawn_holder: SpawnHolder
) -> None:
    process = spawn_holder()
    directory, _ = await _held(computes, process)
    _unwritable_in_scratch(directory)
    _end(process)

    assert await computes.sessions() == []

    assert not directory.exists()


async def test_an_end_removes_a_compute_whose_scratch_holds_a_directory_its_owner_cannot_write(
    computes: HostComputes, spawn_holder: SpawnHolder
) -> None:
    process = spawn_holder()
    directory, ref = await _held(computes, process)
    _unwritable_in_scratch(directory)

    assert await end_compute(ref) is True

    assert _ended(process)
    assert not directory.exists()


@pytest.mark.parametrize("held", [False, True], ids=["not-yet-held", "held"])
async def test_a_compute_of_another_boot_is_removed_and_signals_nothing(
    computes: HostComputes, spawn_holder: SpawnHolder, held: bool
) -> None:
    process = spawn_holder()
    directory = (await _held(computes, process))[0] if held else await computes.make(_session())
    _rewrite_record(directory, boot_id=_OTHER_BOOT)

    assert await computes.sessions() == []

    assert not directory.exists()
    assert process.poll() is None


async def test_a_compute_whose_pid_another_process_took_is_removed_and_signals_nothing(
    computes: HostComputes, spawn_holder: SpawnHolder
) -> None:
    process = spawn_holder()
    directory, _ = await _held(computes, process)
    start_time = ComputeHolder.of_process(process.pid).start_time
    _rewrite_record(directory, holder={"pid": process.pid, "start_time": start_time - 1})

    assert await computes.sessions() == []

    assert not directory.exists()
    assert process.poll() is None


# -- the end --------------------------------------------------------------------------


async def test_an_end_kills_the_holder_and_removes_its_own_directory_alone(
    tmp_path: Path, computes: HostComputes, spawn_holder: SpawnHolder
) -> None:
    ended, other = spawn_holder(), spawn_holder()
    directory, ref = await _held(computes, ended)
    (directory / "scratch").mkdir()
    (directory / "scratch" / "file").write_text("x")
    _, other_ref = await _held(computes, other)
    disk = tmp_path / "disk"
    disk.mkdir()

    assert await end_compute(ref) is True

    assert _ended(ended)
    assert not directory.exists()
    assert other.poll() is None
    assert [compute.provider_ref for compute in await computes.sessions()] == [other_ref]
    assert disk.is_dir()


async def test_an_end_repeated_is_a_no_op(computes: HostComputes, spawn_holder: SpawnHolder) -> None:
    process = spawn_holder()
    _, ref = await _held(computes, process)

    assert await end_compute(ref) is True
    process.wait(WAIT_TIMEOUT_S)

    assert await end_compute(ref) is False


async def test_two_ends_of_one_compute_remove_it_once(computes: HostComputes, spawn_holder: SpawnHolder) -> None:
    process = spawn_holder()
    _, ref = await _held(computes, process)

    assert sorted(await asyncio.gather(end_compute(ref), end_compute(ref))) == [False, True]

    assert _ended(process)


async def test_an_end_kills_the_holder_of_a_directory_removed_from_outside(
    computes: HostComputes, spawn_holder: SpawnHolder
) -> None:
    process = spawn_holder()
    directory, ref = await _held(computes, process)
    shutil.rmtree(directory)

    assert await end_compute(ref) is False

    assert _ended(process)


async def test_an_end_whose_ref_names_another_start_time_signals_nothing(
    computes: HostComputes, spawn_holder: SpawnHolder
) -> None:
    process = spawn_holder()
    directory, ref = await _held(computes, process)
    start_time = ComputeHolder.of_process(process.pid).start_time
    _rewrite_record(directory, holder={"pid": process.pid, "start_time": start_time - 1})

    assert await end_compute(ref | {"holder_start": start_time - 1}) is True

    assert process.poll() is None
    assert not directory.exists()


async def test_a_holder_recorded_before_the_end_of_a_compute_listed_not_yet_held_is_killed(
    computes: HostComputes, spawn_holder: SpawnHolder
) -> None:
    process = spawn_holder()
    directory = await computes.make(_session())
    [listed] = await computes.sessions()
    await record_holder(directory, _session(), ComputeHolder.of_process(process.pid))

    assert listed.provider_ref == {"dir": str(directory)}
    assert await end_compute(listed.provider_ref) is True

    assert _ended(process)
    assert not directory.exists()


async def test_a_holder_recorded_after_the_end_of_its_compute_fails_and_is_left_to_its_creator(
    computes: HostComputes, spawn_holder: SpawnHolder
) -> None:
    process = spawn_holder()
    directory = await computes.make(_session())
    assert await end_compute({"dir": str(directory)}) is True

    with pytest.raises(SandboxError, match="is gone: its record cannot be written"):
        await record_holder(directory, _session(), ComputeHolder.of_process(process.pid))

    assert process.poll() is None
    assert not directory.exists()


async def test_a_holder_gone_between_its_identity_s_read_and_the_signal_is_the_end_done(
    computes: HostComputes, spawn_holder: SpawnHolder, monkeypatch: pytest.MonkeyPatch
) -> None:
    process = spawn_holder()
    directory, ref = await _held(computes, process)
    kill = computes_module._kill_process

    def kill_once_gone(process_fd: int) -> None:
        _end(process)
        kill(process_fd)

    monkeypatch.setattr(computes_module, "_kill_process", kill_once_gone)

    assert await end_compute(ref) is True
    assert not directory.exists()


@pytest.mark.parametrize(("act", "what"), [("_open_process", "opened"), ("_kill_process", "killed")])
async def test_a_holder_that_cannot_be_ended_fails_the_end_and_keeps_its_directory(
    computes: HostComputes,
    spawn_holder: SpawnHolder,
    monkeypatch: pytest.MonkeyPatch,
    act: str,
    what: str,
) -> None:
    process = spawn_holder()
    directory, ref = await _held(computes, process)

    def refuse(*_args: object) -> None:
        raise PermissionError("refused")

    monkeypatch.setattr(computes_module, act, refuse)

    with pytest.raises(SandboxError, match=f"process {process.pid}, cannot be {what}: refused"):
        await end_compute(ref)
    assert (directory / RECORD_NAME).is_file()


@in_virtual_time
async def test_a_holder_that_outlives_its_kill_fails_the_end_and_keeps_its_directory(
    computes: HostComputes, spawn_holder: SpawnHolder, monkeypatch: pytest.MonkeyPatch
) -> None:
    process = spawn_holder()
    directory, ref = await _held(computes, process)
    monkeypatch.setattr(computes_module, "_kill_process", lambda _process_fd: None)

    with pytest.raises(SandboxError, match=f"process {process.pid}, did not end within 10.0s of its kill"):
        await end_compute(ref)
    assert (directory / RECORD_NAME).is_file()


async def test_an_end_cancelled_after_the_kill_leaves_the_directory_to_the_next_reading(
    computes: HostComputes, spawn_holder: SpawnHolder, monkeypatch: pytest.MonkeyPatch
) -> None:
    process = spawn_holder()
    directory, ref = await _held(computes, process)
    killing = asyncio.Event()

    with monkeypatch.context() as patch:
        patch.setattr(computes_module, "_kill_process", lambda _process_fd: killing.set())
        ending = asyncio.create_task(end_compute(ref))
        await wait_reached(killing, "the compute's kill")
        ending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await ending
    assert directory.is_dir()
    _end(process)

    assert await computes.sessions() == []
    assert not directory.exists()


# -- a key's leftovers ------------------------------------------------------------------


async def test_every_leftover_of_a_key_is_ended_and_no_other_key_s(
    tmp_path: Path, computes: HostComputes, spawn_holder: SpawnHolder, caplog: pytest.LogCaptureFixture
) -> None:
    held, dead, other = spawn_holder(), spawn_holder(), spawn_holder()
    held_directory, _ = await _held(computes, held)
    dead_directory, _ = await _held(computes, dead)
    _end(dead)
    unheld_directory = await computes.make(_session())
    unrecorded_directory = _unrecorded(tmp_path, "ws.0a1b2c3d")
    other_directory, _ = await _held(computes, other, _session("ws-2"))
    other_unrecorded = _unrecorded(tmp_path, "ws-2.0a1b2c3d")

    with caplog.at_level(logging.WARNING):
        await computes.end_leftovers(_session(), no_claim_to_lose)

    assert _ended(held)
    leftovers = [held_directory, dead_directory, unheld_directory, unrecorded_directory]
    assert [directory for directory in leftovers if directory.exists()] == []
    assert other.poll() is None
    assert other_directory.is_dir()
    assert other_unrecorded.is_dir()
    assert len(caplog.messages) == 4
    for directory in leftovers:
        [message] = [message for message in caplog.messages if str(directory) in message]
        assert re.search(r"\b(workspace|key) ws\b", message)


async def test_the_claim_is_renewed_once_before_a_leftover_is_ended_and_never_where_none_stands(
    computes: HostComputes, spawn_holder: SpawnHolder
) -> None:
    renewals: list[bool] = []

    async def renew() -> None:
        renewals.append(directory.is_dir())

    directory = await computes.make(_session("ws-2"))
    await computes.end_leftovers(_session(), renew)
    assert renewals == []

    directory, _ = await _held(computes, spawn_holder())
    await computes.end_leftovers(_session(), renew)
    assert renewals == [True]
    assert not directory.exists()


@pytest.mark.parametrize(
    "stop",
    [
        ClaimLostError("the claim was lost at its renewal"),
        SandboxError("the ledger did not answer"),
        asyncio.CancelledError(),
    ],
    ids=["claim-taken", "renewal-failed", "cancelled"],
)
async def test_a_renewal_that_raises_ends_nothing(
    computes: HostComputes, spawn_holder: SpawnHolder, stop: BaseException
) -> None:
    process = spawn_holder()
    directory, _ = await _held(computes, process)

    async def renew() -> None:
        raise stop

    with pytest.raises(type(stop)) as raised:
        await computes.end_leftovers(_session(), renew)
    assert raised.value is stop
    assert directory.is_dir()
    assert process.poll() is None


async def test_a_preparation_s_leftovers_are_ended_by_its_cache_key(
    computes: HostComputes, spawn_holder: SpawnHolder, caplog: pytest.LogCaptureFixture
) -> None:
    process = spawn_holder()
    markers = EnvironmentMarkers(cache_key=_CACHE_KEY)
    directory, _ = await _held(computes, process, markers)
    session = await computes.make(_session())

    await computes.end_leftovers(markers, no_claim_to_lose)

    assert _ended(process)
    assert not directory.exists()
    assert session.is_dir()
    assert caplog.messages == [f"ended the compute {directory} left on prepared environment {_CACHE_KEY}"]


async def test_a_leftover_whose_end_fails_raises_once_every_other_leftover_is_ended(
    computes: HostComputes, spawn_holder: SpawnHolder, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = [spawn_holder(), spawn_holder()]
    directories = [(await _held(computes, process))[0] for process in held]
    tried: list[ProviderRef] = []

    async def first_end_fails(ref: ProviderRef) -> bool:
        tried.append(ref)
        if len(tried) == 1:
            raise SandboxError("the first end failed")
        return await end_compute(ref)

    monkeypatch.setattr(computes_module, "end_compute", first_end_fails)

    with pytest.raises(SandboxError, match="the first end failed"):
        await computes.end_leftovers(_session(), no_claim_to_lose)

    assert len(tried) == 2
    assert [directory.exists() for directory in directories].count(True) == 1
    assert [_ended(process) for process in held].count(True) == 1


async def test_a_leftover_another_worker_ended_meanwhile_is_not_named(
    computes: HostComputes,
    spawn_holder: SpawnHolder,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    process = spawn_holder()
    directory, _ = await _held(computes, process)

    async def end_after_another(ref: ProviderRef) -> bool:
        assert await end_compute(ref) is True
        return await end_compute(ref)

    monkeypatch.setattr(computes_module, "end_compute", end_after_another)

    await computes.end_leftovers(_session(), no_claim_to_lose)

    assert _ended(process)
    assert not directory.exists()
    assert caplog.messages == []
