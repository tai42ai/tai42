"""A worker process on a green pool evaluates jq, in a fresh process started through celery's own patch.

The process is patched by the worker's declared prelude for the pool, binds asyncio's future
chaining as the host's entry does, and is marked as started through it; it evaluates one jq
expression and leaves through the interpreter. It runs in a process group of its own within a
bound, and whatever it left running is killed with its group.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import textwrap
import time

import pytest
from tai42_kit.process_existence import process_group_exists

_BOUND = 60

_EVALUATE = """
import sys

from celery import maybe_patch_concurrency

maybe_patch_concurrency(["worker", "-P", sys.argv[1]])

import asyncio
import json
import os

from tai42_kit.backend.reshaped_threads import bind_future_chaining

bind_future_chaining()
os.environ["TAI_PROCESS_PRELUDE"] = "celery:maybe_patch_concurrency"
os.environ["COMPUTE_WORKERS"] = "1"

from tai42_kit.utils.data.jq_library import NO_LIBRARY
from tai42_kit.utils.data.jq_library_provider import pinned
from tai42_kit.utils.data.jq_util import run_jq_first

with pinned(NO_LIBRARY):
    print(json.dumps(asyncio.run(run_jq_first("[.[] * 2]", [1, 2, 3]))), flush=True)
"""


@pytest.mark.parametrize("pool_name", ["gevent", "eventlet"])
def test_a_green_pool_worker_process_evaluates_jq_and_leaves_nothing_running(pool_name: str) -> None:
    process = subprocess.Popen(
        [sys.executable, "-c", textwrap.dedent(_EVALUATE), pool_name],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        text=True,
        start_new_session=True,
        env={name: value for name, value in os.environ.items() if name != "TAI_PROCESS_PRELUDE"},
    )
    try:
        try:
            stdout, stderr = process.communicate(timeout=_BOUND)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            stdout, stderr = process.communicate()
            pytest.fail(f"the {pool_name} process did not finish within {_BOUND} s:\n{stdout}\n{stderr}")

        assert process.returncode == 0, stderr
        assert json.loads(stdout.strip().splitlines()[-1]) == [2, 4, 6], stderr
        deadline = time.monotonic() + 5
        while process_group_exists(process.pid) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not process_group_exists(process.pid), "the process's compute pool outlived it"
    finally:
        if process_group_exists(process.pid):
            os.killpg(process.pid, signal.SIGKILL)
