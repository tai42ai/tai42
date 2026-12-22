"""A holder the stand-in tools start ends with the test that started it, however that test or its run ends.

A kept holder outlives the worker that started it, as the provider means it to, so each test here
runs a test run of its own over this directory's stand-ins and reads, after each way a test ends,
whether a holder it started still runs.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

from tai42_kit.process_testing import process_has_ended
from tai42_kit.time_testing import WAIT_TIMEOUT_S, poll_until_blocking

from .fake_host import FakeHost

_STAND_INS = ("conftest.py", "fake_host.py", "fake_holder.py")

_CONFIG = """\
[pytest]
addopts = --import-mode=importlib -p no:cacheprovider
asyncio_mode = auto
asyncio_default_fixture_loop_scope = function
"""

_EACH_END = """
import asyncio

from tai42_kit.process_testing import process_has_ended

from .conftest import create_compute
from .fake_host import FakeHost


async def test_a_normal_return(sandbox):
    await create_compute(sandbox)


async def test_a_raise(sandbox):
    await create_compute(sandbox)
    raise AssertionError("the test failed")


async def test_a_cancel(sandbox):
    await create_compute(sandbox)
    raise asyncio.CancelledError


async def test_a_raise_inside_its_cleanup(sandbox):
    await create_compute(sandbox)
    try:
        raise AssertionError("the test failed")
    finally:
        raise OSError("its cleanup failed")


def test_no_holder_of_an_earlier_test_runs(tmp_path_factory):
    logs = tmp_path_factory.getbasetemp().rglob("holders.log")
    pids = [pid for log in logs for pid in FakeHost(log.parent).holder_pids()]
    assert len(pids) == 4
    assert [pid for pid in pids if not process_has_ended(pid)] == []
"""

# The run ends as a test that overruns its timeout ends it: at once, with no teardown.
_RUN_END = """
import os

from .conftest import create_compute


async def test_the_run_ends_mid_test(sandbox):
    await create_compute(sandbox)
    os._exit(3)
"""


def _run(directory: Path, tests: str) -> subprocess.CompletedProcess[str]:
    """Run ``tests`` beside this directory's stand-ins in ``directory``, in a test run of its own."""
    suite = directory / "tests"
    suite.mkdir()
    for name in _STAND_INS:
        shutil.copy(Path(__file__).with_name(name), suite / name)
    (suite / "test_ends.py").write_text(tests)
    (directory / "pytest.ini").write_text(_CONFIG)
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-rA", f"--basetemp={directory / 'base'}", str(suite)],
        cwd=directory,
        capture_output=True,
        text=True,
        timeout=WAIT_TIMEOUT_S,
        check=False,
    )


def _outcomes(output: str) -> dict[str, str]:
    """Each test's outcome as the run's summary lines name it."""
    outcomes: dict[str, str] = {}
    for line in output.splitlines():
        outcome, _, rest = line.partition(" ")
        if outcome in {"PASSED", "FAILED", "ERROR"}:
            outcomes[rest.partition("::")[2].partition(" ")[0]] = outcome
    return outcomes


def _holder_pids(directory: Path) -> list[int]:
    """Each holder's pid the run in ``directory`` started."""
    return [pid for log in (directory / "base").rglob("holders.log") for pid in FakeHost(log.parent).holder_pids()]


def test_no_holder_outlives_the_test_that_started_it_however_the_test_ends(tmp_path: Path) -> None:
    ended = _run(tmp_path, _EACH_END)
    assert _outcomes(ended.stdout) == {
        "test_a_normal_return": "PASSED",
        "test_a_raise": "FAILED",
        "test_a_cancel": "FAILED",
        "test_a_raise_inside_its_cleanup": "FAILED",
        "test_no_holder_of_an_earlier_test_runs": "PASSED",
    }, ended.stdout


def test_no_holder_outlives_a_test_run_that_ends_mid_test(tmp_path: Path) -> None:
    ended = _run(tmp_path, _RUN_END)
    assert ended.returncode == 3, ended.stdout
    pids = _holder_pids(tmp_path)
    assert len(pids) == 1
    poll_until_blocking(lambda: all(process_has_ended(pid) for pid in pids))
