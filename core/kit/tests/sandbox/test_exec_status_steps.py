"""The wrapper's own status steps, each run by a shell alone: they scan no ``/proc``, so they need no namespace.

The wrapper records its argv's status for a kill to read, and at its end hands that status to a
kill's mark, removes its pidfile and its recorded status, and exits with the status.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from tai42_kit.sandbox.exec_status_scripts import end_with_argv_status, record_argv_status
from tai42_kit.time_testing import WAIT_TIMEOUT_S

_EXEC_ID = "steps"


async def _run_step(step: str, *, status: int) -> tuple[int, bytes]:
    """Run ``step`` with the argv's status ``status`` in ``$r`` and the exec's stderr on fd 4: its exit and stderr."""
    proc = await asyncio.create_subprocess_exec(
        "sh", "-c", f"exec 4>&2; r={status}; {step}", _EXEC_ID, stderr=asyncio.subprocess.PIPE
    )
    _, stderr = await asyncio.wait_for(proc.communicate(), WAIT_TIMEOUT_S)
    assert proc.returncode is not None
    return proc.returncode, stderr


async def test_the_record_step_leaves_the_argv_s_status_for_a_kill_to_read(tmp_path: Path) -> None:
    assert await _run_step(record_argv_status(str(tmp_path)), status=7) == (0, b"")

    assert sorted(path.name for path in tmp_path.iterdir()) == [f"tai-exec.{_EXEC_ID}.exited"]
    assert (tmp_path / f"tai-exec.{_EXEC_ID}.exited").read_text() == "7\n"


async def test_the_end_step_hands_the_status_to_a_kill_s_mark_and_exits_with_it(tmp_path: Path) -> None:
    (tmp_path / f"tai-exec.{_EXEC_ID}").write_text("123\n")
    (tmp_path / f"tai-exec.{_EXEC_ID}.exited").write_text("7\n")
    (tmp_path / f"tai-exec.{_EXEC_ID}.kill").touch()

    assert await _run_step(end_with_argv_status(str(tmp_path)), status=7) == (7, b"")

    assert sorted(path.name for path in tmp_path.iterdir()) == [f"tai-exec.{_EXEC_ID}.kill"]
    assert (tmp_path / f"tai-exec.{_EXEC_ID}.kill").read_text() == "7\n"


async def test_the_end_step_with_no_kill_s_mark_leaves_nothing_and_exits_with_the_status(tmp_path: Path) -> None:
    (tmp_path / f"tai-exec.{_EXEC_ID}").write_text("123\n")
    (tmp_path / f"tai-exec.{_EXEC_ID}.exited").write_text("3\n")

    assert await _run_step(end_with_argv_status(str(tmp_path)), status=3) == (3, b"")

    assert list(tmp_path.iterdir()) == []
