"""The host-process compute record: its write, its reading in three states, and its removal under the lock."""

from __future__ import annotations

import asyncio
import errno
import fcntl
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, NoReturn

import pytest
from tai42_contract.sandbox import SandboxDurability, SandboxError

from tai42_kit.sandbox import (
    ComputeHolder,
    ComputeMarkers,
    ComputeState,
    EnvironmentMarkers,
    ListedCompute,
    ListedEnvironment,
    ProviderRef,
    StandingCompute,
    compute_directory_of,
    compute_key_of,
    destroy_recorded_compute,
    host_compute_record,
    list_compute_directories,
    list_compute_directories_of_key,
    list_compute_objects,
    make_compute_directory,
    mint_compute_directory,
    read_standing_computes,
    remove_compute_directory,
    remove_computes_left_on_key,
    write_compute_record,
)
from tai42_kit.sandbox.claims import Claim, ClaimLostError, run_under_claim
from tai42_kit.sandbox.closed_directory_testing import make_unwritable_directory
from tai42_kit.sandbox.host_compute_record import RECORD_NAME, current_boot_id
from tai42_kit.time_testing import WAIT_TIMEOUT_S, in_virtual_time

from .proc_stat import stat_start_time

_FIELDS = {"image": "img:1", "parts": [1, "two", None], "nested": {"ok": True}}
_SESSION_ID = "sbx-record"


def _markers(key: str, durability: SandboxDurability) -> ComputeMarkers:
    return ComputeMarkers(workspace_key=key, row_id=_SESSION_ID, durability=durability, network="none")


class _Ends:
    """The test provider's end of a held compute's holder: it records each end and what it saw then."""

    def __init__(self) -> None:
        self.ended: list[StandingCompute] = []
        self.directory_there: list[bool] = []

    async def __call__(self, compute: StandingCompute) -> None:
        self.ended.append(compute)
        self.directory_there.append(compute.directory.is_dir())


@pytest.fixture
def ends() -> _Ends:
    return _Ends()


@pytest.fixture
def sleeper() -> Iterator[subprocess.Popen[bytes]]:
    child = subprocess.Popen(["sleep", "120"])
    yield child
    child.kill()
    child.wait(WAIT_TIMEOUT_S)


def _compute_dir(root: Path, name: str = "c1") -> Path:
    directory = root / name
    directory.mkdir()
    return directory


def _raw_record(directory: Path, *, boot_id: str, holder: dict[str, int] | None, key: str = "ws-1") -> None:
    """Write a record's bytes as another writer leaves them."""
    payload = {
        "markers": _markers(key, "persistent").model_dump(mode="json"),
        "boot_id": boot_id,
        "holder": holder,
        "fields": {},
    }
    (directory / RECORD_NAME).write_text(json.dumps(payload))


def _hold_lock(directory: Path) -> int:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


@pytest.fixture
def lock_holder(tmp_path: Path) -> Iterator[tuple[Path, subprocess.Popen[bytes]]]:
    """A compute directory with a record whose lock another process holds until the test ends."""
    directory = _compute_dir(tmp_path)
    _raw_record(directory, boot_id=current_boot_id(), holder=None)
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import fcntl, os, sys, time; fd = os.open(sys.argv[1], os.O_RDONLY | os.O_DIRECTORY); "
            "fcntl.flock(fd, fcntl.LOCK_EX); print('locked', flush=True); time.sleep(120)",
            str(directory),
        ],
        stdout=subprocess.PIPE,
    )
    assert holder.stdout is not None
    assert holder.stdout.readline() == b"locked\n"
    yield directory, holder
    holder.kill()
    holder.wait(WAIT_TIMEOUT_S)
    holder.stdout.close()


def _lock_is_free(directory: Path) -> bool:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    finally:
        os.close(fd)
    return True


async def test_a_record_of_this_boot_not_yet_held_lists_as_its_object_with_no_holder(
    tmp_path: Path, ends: _Ends
) -> None:
    directory = _compute_dir(tmp_path)
    await write_compute_record(directory, markers=_markers("ws-1", "ephemeral"), holder=None, fields=_FIELDS)

    [compute] = await read_standing_computes([directory], end_holder=ends)

    assert compute.state is ComputeState.NOT_YET_HELD
    assert compute.record.holder is None
    assert compute.record.boot_id == current_boot_id()
    assert compute.record.fields == _FIELDS
    assert compute.record.markers == _markers("ws-1", "ephemeral")
    assert compute.listed_object == ListedCompute(
        workspace_key="ws-1", durability="ephemeral", row_id=_SESSION_ID, provider_ref={"dir": str(directory)}
    )
    assert ends.ended == []


async def test_a_record_whose_holder_stands_lists_as_held_with_the_provider_s_fields(
    tmp_path: Path, ends: _Ends, sleeper: subprocess.Popen[bytes]
) -> None:
    directory = _compute_dir(tmp_path)
    holder = ComputeHolder.of_process(sleeper.pid)
    await write_compute_record(directory, markers=_markers("ws-1", "persistent"), holder=holder, fields=_FIELDS)

    [compute] = await read_standing_computes([directory], end_holder=ends)

    assert compute.state is ComputeState.HELD
    assert compute.record.holder == ComputeHolder(pid=sleeper.pid, start_time=stat_start_time(sleeper.pid))
    assert compute.record.fields == _FIELDS
    assert compute.record.markers == _markers("ws-1", "persistent")
    assert compute.provider_ref == {
        "dir": str(directory),
        "holder_pid": holder.pid,
        "holder_start": holder.start_time,
        "boot_id": current_boot_id(),
    }
    assert directory.is_dir()


async def test_a_record_carries_every_marker_of_its_compute(tmp_path: Path, ends: _Ends) -> None:
    directory = _compute_dir(tmp_path)
    markers = ComputeMarkers(
        workspace_key="ws-1",
        row_id=None,
        durability="ephemeral",
        network="egress",
        way_hosts=("192.0.2.1", "2001:db8::1"),
    )
    written = await write_compute_record(directory, markers=markers, holder=None, fields=_FIELDS)

    [compute] = await read_standing_computes([directory], end_holder=ends)

    assert compute.record == written
    assert compute.record.markers == markers


async def test_the_compute_of_a_preparation_lists_as_its_environment(tmp_path: Path, ends: _Ends) -> None:
    markers = EnvironmentMarkers(cache_key="sha256:abc")

    made = await make_compute_directory(tmp_path, markers, end_holder=ends)

    assert made.scratch is None
    assert made.directory.name.rpartition(".")[0] == "sha256:abc"
    [compute] = await read_standing_computes([made.directory], end_holder=ends)
    assert compute.record.markers == markers
    assert await list_compute_objects(tmp_path, end_holder=ends) == [ListedEnvironment(cache_key="sha256:abc")]


async def test_a_dead_compute_of_a_preparation_is_removed_naming_its_environment(
    tmp_path: Path, ends: _Ends, caplog: pytest.LogCaptureFixture
) -> None:
    directory = _compute_dir(tmp_path)
    await write_compute_record(directory, markers=EnvironmentMarkers(cache_key="sha256:abc"), holder=_dead_holder())

    with caplog.at_level(logging.WARNING, logger="tai42_kit.sandbox.fallen_compute"):
        assert await list_compute_objects(tmp_path, end_holder=ends) == []

    assert not directory.exists()
    [message] = caplog.messages
    assert f"the compute {directory} of prepared environment sha256:abc" in message


async def test_a_record_naming_a_dead_pid_lists_nothing_and_its_directory_is_removed(
    tmp_path: Path, ends: _Ends, caplog: pytest.LogCaptureFixture
) -> None:
    child = subprocess.Popen(["sleep", "120"])
    directory = _compute_dir(tmp_path)
    await write_compute_record(
        directory,
        markers=_markers("ws-dead", "persistent"),
        holder=ComputeHolder.of_process(child.pid),
    )
    child.kill()
    child.wait(WAIT_TIMEOUT_S)

    with caplog.at_level(logging.WARNING, logger="tai42_kit.sandbox.host_compute_record"):
        assert await read_standing_computes([directory], end_holder=ends) == []

    assert not directory.exists()
    assert ends.ended == []
    assert any("ws-dead" in message and "no longer runs" in message for message in caplog.messages)


async def test_a_record_whose_holder_ended_unreaped_is_dead(tmp_path: Path, ends: _Ends) -> None:
    child = subprocess.Popen(["sleep", "120"])
    directory = _compute_dir(tmp_path)
    await write_compute_record(
        directory,
        markers=_markers("ws-1", "persistent"),
        holder=ComputeHolder.of_process(child.pid),
    )
    os.kill(child.pid, signal.SIGKILL)
    os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
    try:
        assert await read_standing_computes([directory], end_holder=ends) == []
        assert not directory.exists()
    finally:
        child.wait(WAIT_TIMEOUT_S)


async def test_a_record_naming_a_live_pid_with_another_start_time_is_dead(tmp_path: Path, ends: _Ends) -> None:
    directory = _compute_dir(tmp_path)
    own = ComputeHolder.of_process(os.getpid())
    _raw_record(directory, boot_id=current_boot_id(), holder={"pid": own.pid, "start_time": own.start_time - 1})

    assert await read_standing_computes([directory], end_holder=ends) == []
    assert not directory.exists()
    assert ends.ended == []


@pytest.mark.parametrize("held", [False, True], ids=["not-yet-held", "held"])
async def test_a_record_of_another_boot_is_dead(tmp_path: Path, ends: _Ends, held: bool) -> None:
    directory = _compute_dir(tmp_path)
    own = ComputeHolder.of_process(os.getpid())
    _raw_record(
        directory,
        boot_id="00000000-0000-0000-0000-000000000000",
        holder={"pid": own.pid, "start_time": own.start_time} if held else None,
    )

    assert await read_standing_computes([directory], end_holder=ends) == []
    assert not directory.exists()
    assert ends.ended == []


async def test_a_write_interrupted_before_its_rename_leaves_the_record_as_it_was(
    tmp_path: Path, ends: _Ends, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = _compute_dir(tmp_path)
    await write_compute_record(directory, markers=_markers("ws-1", "persistent"), holder=None, fields=_FIELDS)
    before = (directory / RECORD_NAME).read_bytes()

    def interrupted(*args: object, **kwargs: object) -> None:
        raise OSError("interrupted before the rename")

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", interrupted)
        with pytest.raises(SandboxError, match="cannot be written"):
            await write_compute_record(
                directory,
                markers=_markers("ws-1", "persistent"),
                holder=ComputeHolder.of_process(os.getpid()),
            )

    assert (directory / RECORD_NAME).read_bytes() == before
    [compute] = await read_standing_computes([directory], end_holder=ends)
    assert compute.state is ComputeState.NOT_YET_HELD
    assert compute.record.fields == _FIELDS
    assert compute.record.markers == _markers("ws-1", "persistent")


async def test_a_compute_directory_with_no_record_is_passed_over(tmp_path: Path, ends: _Ends) -> None:
    directory = _compute_dir(tmp_path)

    assert await read_standing_computes([directory], end_holder=ends) == []
    assert await remove_compute_directory(directory, end_holder=ends) is False
    assert directory.is_dir()


async def test_a_record_gone_between_the_root_s_listing_and_its_read_lists_nothing(tmp_path: Path, ends: _Ends) -> None:
    assert await read_standing_computes([tmp_path / "gone"], end_holder=ends) == []
    assert await remove_compute_directory(tmp_path / "gone", end_holder=ends) is False


@pytest.mark.parametrize(
    "content",
    [b"\x00\xffnot json", b'{"workspace_key": "ws-1"}', b'{"workspace_key": 7, "durability": "x"}'],
    ids=["bytes", "part-of-a-record", "wrong-types"],
)
async def test_a_record_whose_bytes_are_no_record_fails_the_listing(
    tmp_path: Path, ends: _Ends, content: bytes
) -> None:
    directory = _compute_dir(tmp_path)
    (directory / RECORD_NAME).write_bytes(content)

    with pytest.raises(SandboxError, match="holds no compute record"):
        await read_standing_computes([directory], end_holder=ends)
    assert directory.is_dir()


async def test_a_write_into_a_directory_gone_fails(tmp_path: Path) -> None:
    with pytest.raises(SandboxError, match="is gone"):
        await write_compute_record(tmp_path / "gone", markers=_markers("ws-1", "ephemeral"), holder=None)


async def test_the_holder_write_first_then_the_removal_ends_the_holder_before_the_directory_goes(
    tmp_path: Path, ends: _Ends
) -> None:
    directory = _compute_dir(tmp_path)
    await write_compute_record(directory, markers=_markers("ws-1", "ephemeral"), holder=None)
    [listed] = await read_standing_computes([directory], end_holder=ends)
    assert listed.state is ComputeState.NOT_YET_HELD
    # The holder's write holds the lock; the removal of the not-yet-held listing waits on it.
    writer_lock = _hold_lock(directory)
    try:
        removal = asyncio.create_task(remove_compute_directory(directory, end_holder=ends))
        await asyncio.sleep(0.2)
        assert not removal.done()
        _raw_record(directory, boot_id=current_boot_id(), holder=ComputeHolder.of_process(os.getpid()).model_dump())
    finally:
        os.close(writer_lock)

    assert await removal is True
    assert [compute.state for compute in ends.ended] == [ComputeState.HELD]
    assert ends.ended[0].record.holder == ComputeHolder.of_process(os.getpid())
    assert ends.directory_there == [True]
    assert not directory.exists()


async def test_the_removal_first_then_the_holder_write_fails_as_a_directory_gone(tmp_path: Path, ends: _Ends) -> None:
    directory = _compute_dir(tmp_path)
    await write_compute_record(directory, markers=_markers("ws-1", "ephemeral"), holder=None)
    # The removal holds the lock; the write of the holder waits on it and finds the directory gone.
    removal_lock = _hold_lock(directory)
    try:
        write = asyncio.create_task(
            write_compute_record(
                directory,
                markers=_markers("ws-1", "ephemeral"),
                holder=ComputeHolder.of_process(os.getpid()),
            )
        )
        await asyncio.sleep(0.2)
        assert not write.done()
        shutil.rmtree(directory)
    finally:
        os.close(removal_lock)

    with pytest.raises(SandboxError, match="is gone"):
        await write
    assert not directory.exists()
    assert ends.ended == []


async def test_the_lock_is_released_by_a_writer_that_dies_holding_it(tmp_path: Path, ends: _Ends) -> None:
    directory = _compute_dir(tmp_path)
    await write_compute_record(directory, markers=_markers("ws-1", "ephemeral"), holder=None)
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import fcntl, os, sys, time; fd = os.open(sys.argv[1], os.O_RDONLY | os.O_DIRECTORY); "
            "fcntl.flock(fd, fcntl.LOCK_EX); print('locked', flush=True); time.sleep(120)",
            str(directory),
        ],
        stdout=subprocess.PIPE,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline() == b"locked\n"
        removal = asyncio.create_task(remove_compute_directory(directory, end_holder=ends))
        await asyncio.sleep(0.2)
        assert not removal.done()
        holder.kill()
        holder.wait(WAIT_TIMEOUT_S)
        assert await asyncio.wait_for(removal, WAIT_TIMEOUT_S) is True
    finally:
        holder.kill()
        holder.wait(WAIT_TIMEOUT_S)
        assert holder.stdout is not None
        holder.stdout.close()
    assert not directory.exists()


@in_virtual_time
async def test_a_cancelled_wait_on_the_lock_releases_it(tmp_path: Path, ends: _Ends) -> None:
    directory = _compute_dir(tmp_path)
    await write_compute_record(directory, markers=_markers("ws-1", "ephemeral"), holder=None)
    other = _hold_lock(directory)
    removal = asyncio.create_task(remove_compute_directory(directory, end_holder=ends))
    await asyncio.sleep(0.2)
    removal.cancel()
    await asyncio.sleep(0.1)
    os.close(other)
    with pytest.raises(asyncio.CancelledError):
        await removal
    assert directory.is_dir()
    assert await asyncio.wait_for(remove_compute_directory(directory, end_holder=ends), WAIT_TIMEOUT_S) is True


async def test_two_readers_of_one_root_over_one_dead_record_remove_it_once_and_neither_errs(
    tmp_path: Path, ends: _Ends, caplog: pytest.LogCaptureFixture
) -> None:
    directory = _compute_dir(tmp_path)
    _raw_record(directory, boot_id="00000000-0000-0000-0000-000000000000", holder=None, key="ws-twice")

    with caplog.at_level(logging.WARNING, logger="tai42_kit.sandbox.host_compute_record"):
        first, second = await asyncio.gather(
            read_standing_computes([directory], end_holder=ends),
            read_standing_computes([directory], end_holder=ends),
        )

    assert (first, second) == ([], [])
    assert not directory.exists()
    assert sum("ws-twice" in message for message in caplog.messages) == 1


async def test_the_destroy_s_removal_of_a_held_compute_ends_its_holder_first(
    tmp_path: Path, ends: _Ends, sleeper: subprocess.Popen[bytes]
) -> None:
    directory = _compute_dir(tmp_path)
    (directory / "scratch").mkdir()
    (directory / "scratch" / "file").write_text("x")
    await write_compute_record(
        directory,
        markers=_markers("ws-1", "ephemeral"),
        holder=ComputeHolder.of_process(sleeper.pid),
    )

    assert await remove_compute_directory(directory, end_holder=ends) is True

    assert [compute.record.holder for compute in ends.ended] == [ComputeHolder.of_process(sleeper.pid)]
    assert ends.directory_there == [True]
    assert not directory.exists()


async def test_a_removal_whose_holder_end_raises_keeps_the_directory(tmp_path: Path) -> None:
    directory = _compute_dir(tmp_path)
    await write_compute_record(
        directory,
        markers=_markers("ws-1", "ephemeral"),
        holder=ComputeHolder.of_process(os.getpid()),
    )

    async def failing(compute: StandingCompute) -> None:
        raise SandboxError("the holder could not be ended")

    with pytest.raises(SandboxError, match="could not be ended"):
        await remove_compute_directory(directory, end_holder=failing)
    assert (directory / RECORD_NAME).is_file()


def test_a_process_that_does_not_stand_cannot_hold_a_compute() -> None:
    child = subprocess.Popen(["true"])
    child.wait(WAIT_TIMEOUT_S)
    with pytest.raises(SandboxError, match="does not stand"):
        ComputeHolder.of_process(child.pid)


async def test_a_removal_waiting_on_a_lock_another_process_holds_ends_at_its_cancel_and_takes_no_lock(
    lock_holder: tuple[Path, subprocess.Popen[bytes]], ends: _Ends
) -> None:
    directory, holder = lock_holder
    removal = asyncio.create_task(remove_compute_directory(directory, end_holder=ends))
    await asyncio.sleep(0.2)
    assert not removal.done()

    removal.cancel()
    done, _ = await asyncio.wait([removal], timeout=WAIT_TIMEOUT_S)

    assert done
    assert removal.cancelled()
    holder.kill()
    holder.wait(WAIT_TIMEOUT_S)
    assert _lock_is_free(directory)
    assert (directory / RECORD_NAME).is_file()


@in_virtual_time
async def test_a_held_removal_cancelled_while_another_process_holds_its_lock_ends_within_the_claim_s_timeout(
    lock_holder: tuple[Path, subprocess.Popen[bytes]], ends: _Ends
) -> None:
    directory, _ = lock_holder

    async def renew() -> bool:
        return True

    async def release(_removed: bool) -> bool:
        return True

    async def abort() -> None:
        return None

    loop = asyncio.get_running_loop()
    started = loop.time()
    held = asyncio.create_task(
        run_under_claim(
            lambda: remove_compute_directory(directory, end_holder=ends),
            claim=Claim.new(0.3),
            renew=renew,
            release=release,
            abort=abort,
            what="the destroy",
        )
    )
    await asyncio.sleep(0.1)
    held.cancel()
    done, _ = await asyncio.wait([held], timeout=WAIT_TIMEOUT_S)

    assert done
    assert loop.time() - started <= 0.3
    assert held.cancelled()
    assert directory.is_dir()


def _dead_holder() -> ComputeHolder:
    child = subprocess.Popen(["true"])
    holder = ComputeHolder(pid=child.pid, start_time=stat_start_time(child.pid))
    child.wait(WAIT_TIMEOUT_S)
    return holder


async def _dead_compute(root: Path) -> Path:
    """A compute directory whose record names a dead holder, with a scratch directory holding a file."""
    directory = _compute_dir(root)
    await write_compute_record(directory, markers=_markers("ws-dead", "ephemeral"), holder=_dead_holder())
    (directory / "scratch").mkdir()
    (directory / "scratch" / "f").write_text("x")
    return directory


async def _failed_removal_of(directory: Path, ends: _Ends) -> SandboxError:
    """The failure the reading of the dead compute ``directory`` gives with it, its removal failing."""
    [compute] = await read_standing_computes([directory], end_holder=ends)
    assert (compute.directory, compute.state) == (directory, ComputeState.DEAD)
    assert compute.removal_failure is not None
    assert compute.listed_object.removal_failure is compute.removal_failure
    return compute.removal_failure


def _busy(*args: object, **kwargs: object) -> NoReturn:
    raise OSError(errno.EBUSY, "busy")


def _busy_at(directory: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the ``rmdir`` of ``directory`` itself fail as busy; every other ``rmdir`` runs."""
    rmdir = os.rmdir

    def busy_rmdir(path: str | os.PathLike[str], *, dir_fd: int | None = None) -> None:
        if path == directory:
            _busy()
        rmdir(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "rmdir", busy_rmdir)


async def test_a_dead_compute_whose_scratch_holds_a_directory_its_owner_cannot_write_is_removed(
    tmp_path: Path, ends: _Ends
) -> None:
    directory = await _dead_compute(tmp_path)
    make_unwritable_directory(directory / "scratch" / "home" / "go" / "pkg" / "mod" / "m@v1")

    assert await read_standing_computes([directory], end_holder=ends) == []

    assert not directory.exists()


async def test_a_removal_failing_in_the_entries_leaves_the_record_standing_for_the_next_reading(
    tmp_path: Path, ends: _Ends, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = await _dead_compute(tmp_path)

    with monkeypatch.context() as patch:
        patch.setattr(host_compute_record, "remove_host_tree", _busy)
        failure = await _failed_removal_of(directory, ends)

    assert "cannot be removed: [Errno 16] busy" in str(failure)
    assert (directory / RECORD_NAME).is_file()
    assert await read_standing_computes([directory], end_holder=ends) == []
    assert not directory.exists()


async def test_a_removal_whose_directory_cannot_go_writes_its_record_back_for_the_next_reading(
    tmp_path: Path, ends: _Ends, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = await _dead_compute(tmp_path)
    before = (directory / RECORD_NAME).read_bytes()

    with monkeypatch.context() as patch:
        _busy_at(directory, patch)
        failure = await _failed_removal_of(directory, ends)

    assert "cannot be removed: [Errno 16] busy" in str(failure)
    [note] = failure.__notes__
    assert note.startswith(f"the compute {directory} of workspace ws-dead no longer stands: ")
    assert sorted(path.name for path in directory.iterdir()) == [RECORD_NAME]
    assert (directory / RECORD_NAME).read_bytes() == before
    assert await read_standing_computes([directory], end_holder=ends) == []
    assert not directory.exists()


async def test_a_removal_whose_directory_cannot_go_and_whose_record_cannot_be_written_back_says_so(
    tmp_path: Path, ends: _Ends, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = await _dead_compute(tmp_path)

    with monkeypatch.context() as patch:
        _busy_at(directory, patch)
        patch.setattr(os, "replace", _busy)
        failure = await _failed_removal_of(directory, ends)

    assert "cannot be removed: [Errno 16] busy" in str(failure)
    note, _ = failure.__notes__
    assert note.startswith(f"its record could not be written back: the compute record in {directory} cannot be written")
    assert not (directory / RECORD_NAME).exists()
    assert await read_standing_computes([directory], end_holder=ends) == []


async def test_a_made_compute_directory_holds_its_record_not_yet_held(tmp_path: Path) -> None:
    markers = _markers("ws-made", "ephemeral")

    made = await make_compute_directory(tmp_path / "computes", markers, end_holder=_Ends())

    assert made.directory.parent == tmp_path / "computes"
    assert made.directory.name.partition(".")[0] == "ws-made"
    assert made.scratch is not None
    assert made.scratch.parent == made.directory
    assert list_compute_directories(tmp_path / "computes") == [made.directory]
    [compute] = await read_standing_computes([made.directory], end_holder=_Ends())
    assert compute.state is ComputeState.NOT_YET_HELD
    assert compute.record.holder is None
    assert compute.record.markers == markers


async def test_the_create_door_s_fields_reach_the_record(tmp_path: Path) -> None:
    markers = _markers("ws-fields", "persistent")
    fields = {"way_hosts": ["api.eu.example.test"], "engine_hosts": []}

    made = await make_compute_directory(tmp_path, markers, end_holder=_Ends(), fields=fields)

    [compute] = await read_standing_computes([made.directory], end_holder=_Ends())
    assert compute.record.fields == fields


async def test_a_made_compute_directory_with_no_fields_records_none(tmp_path: Path) -> None:
    made = await make_compute_directory(tmp_path, _markers("ws-bare", "persistent"), end_holder=_Ends())

    [compute] = await read_standing_computes([made.directory], end_holder=_Ends())
    assert compute.record.fields == {}


async def test_a_made_persistent_compute_directory_has_no_scratch(tmp_path: Path) -> None:
    markers = _markers("ws-kept", "persistent")

    made = await make_compute_directory(tmp_path, markers, end_holder=_Ends())

    assert made.scratch is None
    assert sorted(path.name for path in made.directory.iterdir()) == [RECORD_NAME]


async def test_a_compute_directory_whose_record_cannot_be_written_is_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    markers = _markers("ws-1", "ephemeral")

    def interrupted(*args: object, **kwargs: object) -> None:
        raise OSError("interrupted before the rename")

    monkeypatch.setattr(os, "replace", interrupted)
    with pytest.raises(SandboxError, match="cannot be written"):
        await make_compute_directory(tmp_path, markers, end_holder=_Ends())
    assert list_compute_directories(tmp_path) == []


async def test_a_compute_directory_whose_record_cannot_be_written_nor_its_directory_removed_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    markers = _markers("ws-1", "ephemeral")

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", _busy)
        patch.setattr(shutil, "rmtree", _busy)
        with pytest.raises(SandboxError, match="cannot be written") as raised:
            await make_compute_directory(tmp_path, markers, end_holder=_Ends())

    [directory] = list_compute_directories(tmp_path)
    assert raised.value.__notes__ == [f"the compute directory {directory} could not be removed: [Errno 16] busy"]


def test_the_compute_directories_of_a_parent_not_there_are_none(tmp_path: Path) -> None:
    assert list_compute_directories(tmp_path / "absent") == []


async def test_the_compute_directories_of_a_key_are_those_made_for_it_alone(tmp_path: Path) -> None:
    first = await make_compute_directory(tmp_path, _markers("ws", "persistent"), end_holder=_Ends())
    second = await make_compute_directory(tmp_path, _markers("ws", "persistent"), end_holder=_Ends())
    await make_compute_directory(tmp_path, _markers("ws-2", "persistent"), end_holder=_Ends())
    (tmp_path / "ws").mkdir()

    assert list_compute_directories_of_key(tmp_path, "ws") == sorted([first.directory, second.directory])
    assert list_compute_directories_of_key(tmp_path / "absent", "ws") == []


def test_a_minted_name_that_stands_mints_again_each_name_carrying_its_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    minted = iter(["aaaaaaaa", "aaaaaaaa", "bbbbbbbb"])
    monkeypatch.setattr(host_compute_record.secrets, "token_hex", lambda _size: next(minted))

    first, second = mint_compute_directory(tmp_path / "parent", "ws"), mint_compute_directory(tmp_path / "parent", "ws")

    assert [first.name, second.name] == ["ws.aaaaaaaa", "ws.bbbbbbbb"]
    assert sorted(os.listdir(tmp_path / "parent")) == ["ws.aaaaaaaa", "ws.bbbbbbbb"]
    assert [compute_key_of(first), compute_key_of(second)] == ["ws", "ws"]


async def test_the_computes_left_on_a_key_are_removed_after_the_renewal_another_key_s_kept(
    tmp_path: Path, ends: _Ends, caplog: pytest.LogCaptureFixture, sleeper: subprocess.Popen[bytes]
) -> None:
    left = await make_compute_directory(tmp_path, _markers("ws", "persistent"), end_holder=ends)
    await write_compute_record(
        left.directory, markers=left.record.markers, holder=ComputeHolder.of_process(sleeper.pid)
    )
    other = await make_compute_directory(tmp_path, _markers("ws-2", "persistent"), end_holder=ends)
    standing_at_the_renewal: list[bool] = []

    async def _renew() -> None:
        standing_at_the_renewal.append(left.directory.is_dir())

    with caplog.at_level(logging.WARNING, logger=host_compute_record.__name__):
        await remove_computes_left_on_key(tmp_path, "ws", renew=_renew, end_holder=ends)

    assert standing_at_the_renewal == [True]
    assert not left.directory.exists()
    assert other.directory.is_dir()
    assert [compute.directory for compute in ends.ended] == [left.directory]
    assert [r.getMessage() for r in caplog.records if r.name == host_compute_record.__name__] == [
        f"removed the compute {left.directory} left on key ws"
    ]


async def test_a_key_where_nothing_stands_takes_no_renewal(tmp_path: Path, ends: _Ends) -> None:
    other = await make_compute_directory(tmp_path, _markers("ws-2", "persistent"), end_holder=ends)

    async def _lost() -> None:
        raise ClaimLostError("the claim of the create was lost at its renewal")

    await remove_computes_left_on_key(tmp_path, "ws", renew=_lost, end_holder=ends)

    assert other.directory.is_dir()


async def test_a_leftover_this_call_did_not_remove_is_not_reported(
    tmp_path: Path, ends: _Ends, caplog: pytest.LogCaptureFixture
) -> None:
    recordless = tmp_path / "ws.0123"
    recordless.mkdir()
    renewals: list[None] = []

    async def _renew() -> None:
        renewals.append(None)

    with caplog.at_level(logging.WARNING, logger=host_compute_record.__name__):
        await remove_computes_left_on_key(tmp_path, "ws", renew=_renew, end_holder=ends)

    assert renewals == [None]
    assert recordless.is_dir()
    assert [r for r in caplog.records if r.name == host_compute_record.__name__] == []


@pytest.mark.parametrize(
    "stop",
    [
        ClaimLostError("the claim of the create was lost at its renewal"),
        SandboxError("the ledger did not answer"),
        asyncio.CancelledError(),
    ],
    ids=["claim-taken", "renewal-failed", "cancelled"],
)
async def test_a_renewal_that_raises_removes_nothing_and_its_error_propagates(
    tmp_path: Path, ends: _Ends, stop: BaseException
) -> None:
    standing = await make_compute_directory(tmp_path, _markers("ws", "persistent"), end_holder=ends)

    async def _renew() -> None:
        raise stop

    with pytest.raises(type(stop)) as stopped:
        await remove_computes_left_on_key(tmp_path, "ws", renew=_renew, end_holder=ends)

    assert stopped.value is stop
    assert standing.directory.is_dir()
    assert ends.ended == []


async def test_the_compute_objects_of_a_parent_are_its_standing_computes_its_dead_one_removed(
    tmp_path: Path, ends: _Ends, sleeper: subprocess.Popen[bytes]
) -> None:
    held = _compute_dir(tmp_path, "held")
    await write_compute_record(
        held,
        markers=_markers("ws-held", "persistent"),
        holder=ComputeHolder.of_process(sleeper.pid),
    )
    not_yet_held = _compute_dir(tmp_path, "not-yet-held")
    await write_compute_record(not_yet_held, markers=_markers("ws-new", "ephemeral"), holder=None)
    dead = _compute_dir(tmp_path, "dead")
    await write_compute_record(dead, markers=_markers("ws-dead", "ephemeral"), holder=_dead_holder())
    recordless = _compute_dir(tmp_path, "recordless")

    listed = await list_compute_objects(tmp_path, end_holder=ends)

    assert listed == [
        ListedCompute(
            workspace_key="ws-held",
            durability="persistent",
            row_id=_SESSION_ID,
            provider_ref={
                "dir": str(held),
                "holder_pid": sleeper.pid,
                "holder_start": stat_start_time(sleeper.pid),
                "boot_id": current_boot_id(),
            },
        ),
        ListedCompute(
            workspace_key="ws-new",
            durability="ephemeral",
            row_id=_SESSION_ID,
            provider_ref={"dir": str(not_yet_held)},
        ),
    ]
    assert not dead.exists()
    assert recordless.is_dir()
    assert ends.ended == []


async def test_a_dead_compute_that_cannot_be_removed_leaves_the_reading_of_the_others_whole(
    tmp_path: Path, ends: _Ends, monkeypatch: pytest.MonkeyPatch
) -> None:
    stuck = await _dead_compute(tmp_path)
    live = await make_compute_directory(tmp_path, _markers("ws-live", "persistent"), end_holder=ends)
    dead = _compute_dir(tmp_path, "z-dead")
    await write_compute_record(dead, markers=_markers("ws-other", "persistent"), holder=_dead_holder())

    with monkeypatch.context() as patch:
        _busy_at(stuck, patch)
        listed = await list_compute_objects(tmp_path, end_holder=ends)

    assert {obj.workspace_key: obj.removal_failure is None for obj in listed if isinstance(obj, ListedCompute)} == {
        "ws-dead": False,
        "ws-live": True,
    }
    assert live.directory.is_dir()
    assert not dead.exists()


async def test_the_compute_objects_of_a_parent_not_there_are_none(tmp_path: Path, ends: _Ends) -> None:
    assert await list_compute_objects(tmp_path / "absent", end_holder=ends) == []


def _symlinked(root: Path) -> Path:
    link = root.parent / "link-root"
    link.symlink_to(root, target_is_directory=True)
    return link


def _dotted(root: Path) -> Path:
    return root / ".." / root.name


@pytest.mark.parametrize("spell", [_symlinked, _dotted], ids=["symlink", "dotdot"])
async def test_a_compute_made_under_another_spelling_of_its_parent_has_one_name_under_every_spelling(
    tmp_path: Path, ends: _Ends, spell: Callable[[Path], Path]
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    spelled = spell(root)

    made = await make_compute_directory(spelled / "computes", _markers("ws-1", "persistent"), end_holder=ends)

    assert made.directory.parent == root / "computes"
    for parent in (root / "computes", spelled / "computes"):
        [obj] = await list_compute_objects(parent, end_holder=ends)
        assert isinstance(obj, ListedCompute)
        assert obj.provider_ref == made.provider_ref
        assert compute_directory_of(obj.provider_ref) == made.directory


async def test_the_destroy_of_a_listed_held_compute_ends_its_holder_and_removes_it_and_again_is_a_no_op(
    tmp_path: Path, ends: _Ends, sleeper: subprocess.Popen[bytes]
) -> None:
    directory = _compute_dir(tmp_path)
    (directory / "scratch").mkdir()
    (directory / "scratch" / "file").write_text("x")
    await write_compute_record(
        directory,
        markers=_markers("ws-1", "ephemeral"),
        holder=ComputeHolder.of_process(sleeper.pid),
    )
    [obj] = await list_compute_objects(tmp_path, end_holder=ends)
    assert isinstance(obj, ListedCompute)

    assert await destroy_recorded_compute(obj.provider_ref, end_holder=ends) is True

    assert [compute.directory for compute in ends.ended] == [directory]
    assert ends.directory_there == [True]
    assert not directory.exists()
    assert await destroy_recorded_compute(obj.provider_ref, end_holder=ends) is False
    assert len(ends.ended) == 1


@pytest.mark.parametrize("ref", [{}, {"dir": 7}, {"dir": "relative/c1"}, {"dir": None}])
async def test_a_ref_naming_no_compute_directory_destroys_nothing(ends: _Ends, ref: ProviderRef) -> None:
    with pytest.raises(SandboxError, match="names no compute directory"):
        await destroy_recorded_compute(ref, end_holder=ends)
    assert ends.ended == []


def test_a_boot_id_the_host_does_not_give_fails_loudly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_compute_record, "_BOOT_ID_PATH", tmp_path / "absent")

    with pytest.raises(SandboxError, match="the host's boot id cannot be read"):
        current_boot_id()


async def test_a_compute_directory_under_a_parent_that_is_a_file_cannot_be_made(tmp_path: Path) -> None:
    parent = tmp_path / "file"
    parent.write_text("x")

    with pytest.raises(SandboxError, match="cannot be made"):
        await make_compute_directory(parent, _markers("ws-1", "ephemeral"), end_holder=_Ends())


async def test_a_compute_directory_whose_workspace_cannot_be_made_is_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tempfile, "mkdtemp", _busy)

    with pytest.raises(SandboxError, match=r"the workspace in the compute directory .* cannot be made: \[Errno 16\]"):
        await make_compute_directory(tmp_path, _markers("ws-1", "ephemeral"), end_holder=_Ends())
    assert list_compute_directories(tmp_path) == []


def test_the_compute_directories_of_a_parent_that_is_a_file_cannot_be_read(tmp_path: Path) -> None:
    parent = tmp_path / "file"
    parent.write_text("x")

    with pytest.raises(SandboxError, match=r"the compute directories in .* cannot be read"):
        list_compute_directories(parent)


async def test_a_record_that_cannot_be_read_fails_the_listing(tmp_path: Path, ends: _Ends) -> None:
    directory = _compute_dir(tmp_path)
    (directory / RECORD_NAME).mkdir()

    with pytest.raises(SandboxError, match=r"the compute record in .* cannot be read"):
        await read_standing_computes([directory], end_holder=ends)


async def test_a_removal_of_a_compute_path_that_is_no_directory_fails(tmp_path: Path, ends: _Ends) -> None:
    path = tmp_path / "file"
    path.write_text("x")

    with pytest.raises(SandboxError, match=r"the directory .* cannot be opened"):
        await remove_compute_directory(path, end_holder=ends)


async def test_a_lock_the_host_refuses_fails_the_removal(
    tmp_path: Path, ends: _Ends, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = await _dead_compute(tmp_path)
    monkeypatch.setattr(fcntl, "flock", _busy)

    with pytest.raises(SandboxError, match=r"the lock on the directory .* cannot be taken: \[Errno 16\]"):
        await remove_compute_directory(directory, end_holder=ends)
    assert (directory / RECORD_NAME).is_file()


async def test_the_removal_of_a_dead_compute_removes_its_files_and_its_directories(tmp_path: Path, ends: _Ends) -> None:
    directory = await _dead_compute(tmp_path)
    (directory / "file").write_text("x")

    assert await remove_compute_directory(directory, end_holder=ends)
    assert not directory.exists()


def _gone_at(name: str, real: Callable[..., None]) -> Callable[..., None]:
    """``real``, where at the path ``name`` another remover removes it first and this call finds it gone."""

    def gone(path: str | os.PathLike[str], *args: object, **kwargs: object) -> None:
        real(path, *args, **kwargs)
        if os.fspath(path) == name:
            raise FileNotFoundError(errno.ENOENT, "gone", name)

    return gone


async def test_an_entry_another_remover_took_first_is_passed_over(
    tmp_path: Path, ends: _Ends, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = await _dead_compute(tmp_path)
    (directory / "file").write_text("x")
    monkeypatch.setattr(os, "unlink", _gone_at("file", os.unlink))

    assert await remove_compute_directory(directory, end_holder=ends)
    assert not directory.exists()


async def test_a_record_another_remover_took_first_is_no_removal_of_this_call(
    tmp_path: Path, ends: _Ends, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = await _dead_compute(tmp_path)
    monkeypatch.setattr(os, "unlink", _gone_at(RECORD_NAME, os.unlink))

    assert not await remove_compute_directory(directory, end_holder=ends)
    assert not (directory / RECORD_NAME).exists()


async def test_a_directory_another_remover_took_first_is_no_removal_of_this_call(
    tmp_path: Path, ends: _Ends, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = await _dead_compute(tmp_path)
    monkeypatch.setattr(os, "rmdir", _gone_at(str(directory), os.rmdir))

    assert not await remove_compute_directory(directory, end_holder=ends)
    assert not directory.exists()


def test_a_process_state_the_host_does_not_give_fails_loudly(monkeypatch: pytest.MonkeyPatch) -> None:
    read_text = Path.read_text

    def unreadable(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == Path(f"/proc/{os.getpid()}/stat"):
            _busy()
        return read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", unreadable)

    with pytest.raises(SandboxError, match=rf"the state of process {os.getpid()} cannot be read"):
        ComputeHolder.of_process(os.getpid())
