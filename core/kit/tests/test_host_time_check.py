"""The host-time rule's check finds every wait with no bound, every wait or duration a number bounds on the host clock,
and every wait that returns silently at the one bound, however the file spells its modules."""

from __future__ import annotations

from pathlib import Path

import pytest

from tai42_kit.host_time_check import host_time_break_lines, host_time_breaks


def _breaks_in(tmp_path: Path, source: str) -> list[str]:
    (tmp_path / "case.py").write_text(source)
    return host_time_breaks(tmp_path)


@pytest.mark.parametrize(
    "line",
    [
        "future.result(5)",
        "future.result(timeout=5)",
        "thread.join(2.0)",
        "event.wait(0.5)",
        "event.wait(timeout=1 + 1)",
        "process.communicate(timeout=3)",
        "await asyncio.wait_for(job, 10)",
        "await asyncio.wait_for(job, timeout=10)",
        "await asyncio.wait(tasks, timeout=0.05)",
        "asyncio.timeout(0.2)",
        "assert time.monotonic() - started < 1.0",
        "assert 0.2 <= loop.time() - started < 1",
        "assert asyncio.get_running_loop().time() - started <= 2",
        "assert time.perf_counter() - started == 0.5",
        "assert 3 > time.time() - started",
    ],
)
def test_each_wait_or_duration_a_number_bounds_on_the_host_clock_is_found(tmp_path: Path, line: str) -> None:
    source = f"async def case(future, thread, event, process, job, tasks, loop, started):\n    {line}\n"
    assert _breaks_in(tmp_path, source) == ["case.py:2"]


def test_an_elapsed_time_named_first_and_compared_after_is_found(tmp_path: Path) -> None:
    source = "def case(started):\n    elapsed = time.monotonic() - started\n    assert elapsed < 1.0\n"
    assert _breaks_in(tmp_path, source) == ["case.py:3"]


def test_a_deadline_the_test_reads_the_clock_against_is_found(tmp_path: Path) -> None:
    source = (
        "def case(done):\n"
        "    deadline = time.monotonic() + 5\n"
        "    while not done() and time.monotonic() < deadline:\n"
        "        time.sleep(0.01)\n"
    )
    assert _breaks_in(tmp_path, source) == ["case.py:2"]


@pytest.mark.parametrize(
    "line",
    [
        "future.result(WAIT_TIMEOUT_S)",
        "event.wait(0)",
        "', '.join(names)",
        "assert time.monotonic() - started >= 0.5",
        "assert elapsed_by_name < 1.0",
        "store.write(deadline=time.time() + 60)",
        "assert expiry > time.time() + 29 * 86400",
        "pool.run(job, timeout=0.2)",
        "time.sleep(5)",
        "assert time.process_time() - started < 1.0",
    ],
)
def test_a_named_bound_a_lower_bound_a_time_given_the_product_and_a_sleep_are_not_found(
    tmp_path: Path, line: str
) -> None:
    source = f"def case(future, event, names, process, started, store, expiry, pool, job):\n    {line}\n"
    assert _breaks_in(tmp_path, source) == []


def test_a_test_on_the_virtual_clock_is_not_found_and_its_host_clock_twin_is(tmp_path: Path) -> None:
    source = (
        "@in_virtual_time\n"
        "async def on_the_virtual_clock(loop, started):\n"
        "    await asyncio.wait_for(job(), 0.2)\n"
        "    assert loop.time() - started < 1\n"
        "\n"
        "def run_on_it(loop, started):\n"
        "    async def scenario():\n"
        "        assert loop.time() - started < 1\n"
        "    run_on_virtual_clock(scenario)\n"
        "\n"
        "async def on_the_host_clock(loop, started):\n"
        "    await asyncio.wait_for(job(), 0.2)\n"
        "    assert loop.time() - started < 1\n"
    )
    assert _breaks_in(tmp_path, source) == ["case.py:12", "case.py:13"]


def test_the_sites_name_each_file_under_the_root_and_its_line(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "first.py").write_text("def a(f):\n    f.result(1)\n")
    (tmp_path / "second.py").write_text("\n\ndef b(t):\n    t.join(1)\n")
    assert host_time_breaks(tmp_path) == ["pkg/first.py:2", "second.py:4"]


def test_a_file_s_break_lines_are_its_sites_lines_once_each_in_order(tmp_path: Path) -> None:
    case = tmp_path / "case.py"
    case.write_text("def a(f, t):\n    t.join(1)\n    f.result(1)\n    f.result(2); t.join(3)\n")
    assert host_time_break_lines(case) == [2, 3, 4]


@pytest.mark.parametrize(
    "body",
    [
        "await event.wait()",
        "event.wait()",
        "asyncio.ensure_future(event.wait())",
        "thread.join()",
        "process.communicate()",
        "await asyncio.wait(tasks)",
        "while not done():\n        await asyncio.sleep(0.01)",
        "while True:\n        if done():\n            return\n        time.sleep(0.01)",
        "for _ in range(20):\n        if done():\n            break\n        await asyncio.sleep(0.1)",
    ],
)
def test_each_wait_with_no_bound_is_found(tmp_path: Path, body: str) -> None:
    source = f"async def case(event, thread, process, tasks, done):\n    {body}\n"
    assert _breaks_in(tmp_path, source) == ["case.py:2"]


def test_a_poll_in_a_function_that_reads_no_clock_is_found(tmp_path: Path) -> None:
    source = (
        "async def until_written(path):\n"
        "    while not path.exists():\n"
        "        await asyncio.sleep(0.01)\n"
        "\n"
        "async def case(path):\n"
        "    await asyncio.wait_for(until_written(path), WAIT_TIMEOUT_S)\n"
    )
    assert _breaks_in(tmp_path, source) == ["case.py:2"]


@pytest.mark.parametrize(
    "body",
    [
        'await wait_reached(event, "x")',
        "await park_until(event)",
        "park_until_blocking(event)",
        "await asyncio.Event().wait()",
        "await asyncio.wait_for(event.wait(), WAIT_TIMEOUT_S)",
        "future.result()",
        "while not stop.is_set():\n        items.append(1)\n        await asyncio.sleep(0)",
        "for _ in range(3):\n        await asyncio.sleep(0)",
        "deadline = time.monotonic() + WAIT_TIMEOUT_S\n"
        "    while not done():\n"
        "        assert time.monotonic() < deadline, 'not in time'\n"
        "        await asyncio.sleep(0.01)",
        "async with asyncio.timeout(WAIT_TIMEOUT_S):\n        while not done():\n            await asyncio.sleep(0.01)",
    ],
)
def test_a_named_wait_a_fresh_event_a_bounded_wait_a_done_read_and_a_loop_that_waits_for_nothing_are_not_found(
    tmp_path: Path, body: str
) -> None:
    source = f"async def case(event, tasks, future, stop, items, done):\n    {body}\n"
    assert _breaks_in(tmp_path, source) == []


def test_a_wait_with_no_bound_on_the_virtual_clock_is_not_found(tmp_path: Path) -> None:
    source = "@in_virtual_time\nasync def case(event):\n    await event.wait()\n"
    assert _breaks_in(tmp_path, source) == []


def test_an_override_delegating_to_its_parent_s_method_of_the_same_name_is_not_a_wait(tmp_path: Path) -> None:
    source = "class P(Base):\n    def wait(self) -> None:\n        super().wait()\n"
    assert _breaks_in(tmp_path, source) == []


def test_a_parent_s_wait_called_from_a_method_of_another_name_is_found(tmp_path: Path) -> None:
    source = "class P(Base):\n    def stop(self) -> None:\n        super().join()\n"
    assert _breaks_in(tmp_path, source) == ["case.py:3"]


@pytest.mark.parametrize(
    "body",
    [
        "thread.join()",
        "asyncio.ensure_future(event.wait())",
        "while not done():\n            time.sleep(0.01)",
    ],
)
def test_a_wait_a_timeout_block_cannot_end_is_found(tmp_path: Path, body: str) -> None:
    source = f"async def case(thread, event, done):\n    async with asyncio.timeout(WAIT_TIMEOUT_S):\n        {body}\n"
    assert _breaks_in(tmp_path, source) == ["case.py:3"]


@pytest.mark.parametrize("body", ["await event.wait()", "await asyncio.gather(event.wait(), other.wait())"])
def test_a_wait_a_timeout_block_ends_is_not_found(tmp_path: Path, body: str) -> None:
    source = f"async def case(event, other):\n    async with asyncio.timeout(WAIT_TIMEOUT_S):\n        {body}\n"
    assert _breaks_in(tmp_path, source) == []


@pytest.mark.parametrize(
    "line",
    [
        "await asyncio.to_thread(thread.join)",
        "await asyncio.to_thread(event.wait, 0.5)",
        "loop.run_in_executor(None, event.wait)",
    ],
)
def test_a_wait_handed_to_a_thread_by_reference_is_read_as_that_wait(tmp_path: Path, line: str) -> None:
    source = f"async def case(thread, event, loop):\n    {line}\n"
    assert _breaks_in(tmp_path, source) == ["case.py:2"]


@pytest.mark.parametrize(
    "line",
    ["await asyncio.to_thread(event.wait, WAIT_TIMEOUT_S)", "await asyncio.to_thread(poll_until_blocking, predicate)"],
)
def test_a_wait_handed_to_a_thread_with_a_named_bound_or_a_named_form_is_not_found(tmp_path: Path, line: str) -> None:
    source = f"async def case(event, predicate):\n    {line}\n"
    assert _breaks_in(tmp_path, source) == []


@pytest.mark.parametrize(
    "body",
    [
        "thread.join(WAIT_TIMEOUT_S)",
        "thread.join(timeout=WAIT_TIMEOUT_S)",
        "await asyncio.to_thread(thread.join, WAIT_TIMEOUT_S)",
        "await asyncio.wait(tasks, timeout=WAIT_TIMEOUT_S)",
        "await asyncio.wait(tasks, timeout=bound)",
    ],
)
def test_a_wait_that_returns_silently_at_the_bound_is_found(tmp_path: Path, body: str) -> None:
    source = f"async def case(thread, tasks, bound):\n    {body}\n"
    assert _breaks_in(tmp_path, source) == ["case.py:2"]


@pytest.mark.parametrize(
    "body",
    [
        "poll_until_blocking(lambda: not thread.is_alive())",
        "done, pending = await asyncio.wait(tasks, timeout=WAIT_TIMEOUT_S)",
        "event.wait(WAIT_TIMEOUT_S)",
    ],
)
def test_a_poll_a_read_asyncio_wait_and_a_thrown_away_wait_are_not_found(tmp_path: Path, body: str) -> None:
    source = f"async def case(thread, tasks, event):\n    {body}\n"
    assert _breaks_in(tmp_path, source) == []


@pytest.mark.parametrize(
    ("imports", "body"),
    [
        ("import asyncio as _aio", "done, _ = await _aio.wait(tasks, return_when=_aio.FIRST_COMPLETED)"),
        ("from asyncio import wait", "done, _ = await wait(tasks)"),
        ("from tai42_kit import time_testing", "thread.join(time_testing.WAIT_TIMEOUT_S)"),
        ("from time import monotonic", "assert monotonic() - started < 1.0"),
        ("import time as t", "assert t.monotonic() - started < 1.0"),
    ],
)
def test_a_break_is_found_however_the_file_spells_its_module(tmp_path: Path, imports: str, body: str) -> None:
    source = f"{imports}\nasync def case(tasks, thread, started):\n    {body}\n"
    assert _breaks_in(tmp_path, source) == ["case.py:3"]


@pytest.mark.parametrize(
    ("imports", "body"),
    [
        ("import asyncio as _aio", "await _aio.wait_for(event.wait(), WAIT_TIMEOUT_S)"),
        ("from asyncio import timeout", "async with timeout(WAIT_TIMEOUT_S):\n        await event.wait()"),
        ("import asyncio", "async with asyncio.timeout(WAIT_TIMEOUT_S):\n        await helper(coro=event.wait())"),
        ("from tai42_kit.time_testing import park_until_first_done", "done = await park_until_first_done(tasks)"),
    ],
)
def test_a_bounded_wait_however_spelled_and_a_named_race_are_not_found(tmp_path: Path, imports: str, body: str) -> None:
    source = f"{imports}\nasync def case(event, helper, tasks):\n    {body}\n"
    assert _breaks_in(tmp_path, source) == []
