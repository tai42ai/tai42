"""The fields of a process's stat: read past its command name whatever that name holds, none once it is reaped, even
between the open and the read, and one of them the tick it started at."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from tai42_kit.process_stat import process_stat_fields, start_ticks
from tai42_kit.time_testing import WAIT_TIMEOUT_S


@contextmanager
def _sleeper(program: Path) -> Iterator[subprocess.Popen[bytes]]:
    """A sleeping child run as ``program``, killed and reaped on exit whatever the test's verdict."""
    process = subprocess.Popen([program, "-c", "import time; time.sleep(60)"])
    try:
        yield process
    finally:
        process.kill()
        process.wait(WAIT_TIMEOUT_S)


@pytest.mark.parametrize("name", [b"a) S 1", b"a\xff"], ids=["a parenthesis", "no text"])
def test_the_fields_are_read_past_whatever_the_command_name_holds(tmp_path: Path, name: bytes) -> None:
    program = tmp_path / os.fsdecode(name)
    program.symlink_to(Path(sys.executable))
    with _sleeper(program) as named:
        assert Path(f"/proc/{named.pid}/comm").read_bytes() == name + b"\n"
        assert int(process_stat_fields(named.pid)[1]) == os.getpid()


def test_a_reaped_process_has_no_fields() -> None:
    with _sleeper(Path(sys.executable)) as process:
        pass
    assert process_stat_fields(process.pid) == []


def test_a_process_reaped_between_the_open_and_the_read_has_no_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    read_text = Path.read_text
    with _sleeper(Path(sys.executable)) as process:
        stat_path = Path(f"/proc/{process.pid}/stat")

        def read_once_reaped(path: Path, *args: Any, **kwargs: Any) -> str:
            if path != stat_path:
                return read_text(path, *args, **kwargs)
            with path.open() as stat:
                process.kill()
                process.wait(WAIT_TIMEOUT_S)
                return stat.read()

        monkeypatch.setattr(Path, "read_text", read_once_reaped)
        assert process_stat_fields(process.pid) == []


def test_the_start_is_the_tick_since_boot_the_process_began_at() -> None:
    ticks_per_second = os.sysconf("SC_CLK_TCK")
    before = int(time.clock_gettime(time.CLOCK_BOOTTIME) * ticks_per_second)
    with _sleeper(Path(sys.executable)) as process:
        after = time.clock_gettime(time.CLOCK_BOOTTIME) * ticks_per_second
        assert before - 1 <= start_ticks(process_stat_fields(process.pid)) <= after + 1
