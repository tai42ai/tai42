"""The capability-free test process: a directory's mode bits refuse it a write its owner may not make."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from tai42_kit.capability_testing import argv_without_capabilities
from tai42_kit.time_testing import WAIT_TIMEOUT_S

_WRITE = "import pathlib, sys; pathlib.Path(sys.argv[1], 'f').write_text('x')"


def _write_into(directory: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv_without_capabilities([sys.executable, "-c", _WRITE, str(directory)]),
        capture_output=True,
        text=True,
        timeout=WAIT_TIMEOUT_S,
        check=False,
    )


def test_a_process_without_capabilities_writes_a_directory_its_owner_may_write(tmp_path: Path) -> None:
    written = _write_into(tmp_path)

    assert written.returncode == 0, written.stderr
    assert (tmp_path / "f").read_text() == "x"


def test_a_process_without_capabilities_is_refused_a_directory_closed_to_its_owner(tmp_path: Path) -> None:
    closed = tmp_path / "closed"
    closed.mkdir(mode=0o500)
    try:
        written = _write_into(closed)
    finally:
        closed.chmod(0o700)

    assert written.returncode == 1
    assert written.stderr.splitlines()[-1].startswith("PermissionError: [Errno 13] Permission denied")
    assert not (closed / "f").exists()
