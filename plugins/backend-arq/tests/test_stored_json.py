"""The JSON this backend stores: a job's payload and a schedule's arguments, each written in a process of its own."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

_NESTED = """
import asyncio
import sys

sys.path.insert(0, sys.argv[1])
import conftest
from tai42_contract.backend import IntervalCadence, ScheduleRecord
from tai42_backend_arq import pool
from tai42_backend_arq.schedule_store import ArqScheduleStore
from tai42_backend_arq.settings import job_serializer


def store(value):
    pool.arq_connection = conftest.lease_of(conftest.FakeRedis())
    record = ScheduleRecord(
        name="nested",
        target_kind="tool",
        target_name="sample_tool",
        args=[],
        kwargs={{"value": value}},
        cadence=IntervalCadence(every=60),
        paused=False,
        ownership=conftest.SCHEDULE_OWNERSHIP,
    )
    asyncio.run(ArqScheduleStore().write(record))


for zeros in range(200, 340, 2):
    for _ in range(10):
        value = 0
        for _ in range(200):
            value = [value]
        {write}([0] * zeros + [value])
"""


@pytest.mark.parametrize("write", ["job_serializer", "store"], ids=["job", "schedule"])
def test_a_deep_list_behind_many_numbers_leaves_the_process_alive(write: str) -> None:
    script = _NESTED.format(write=write)
    tests = str(Path(__file__).parent)
    done = subprocess.run([sys.executable, "-c", script, tests], capture_output=True, text=True, timeout=60)
    assert (done.returncode, done.stderr) == (0, "")
