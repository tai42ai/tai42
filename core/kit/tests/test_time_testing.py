"""The time helpers for tests: a wait polls to one bound, the virtual clock jumps to its timers, and the
check finds every wait or duration a number written out bounds on the host clock."""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path

import pytest

from tai42_kit import time_testing
from tai42_kit.time_testing import (
    VirtualClockEventLoop,
    condition_holds_within_bound,
    in_virtual_time,
    literal_host_time_bounds,
    poll_until,
    poll_until_blocking,
    run_on_virtual_clock,
    wait_reached,
)


async def test_a_condition_that_holds_is_answered_true_and_an_awaitable_answer_is_awaited() -> None:
    asks: list[int] = []

    async def holds_on_the_third_ask() -> bool:
        asks.append(1)
        return len(asks) == 3

    assert await condition_holds_within_bound(holds_on_the_third_ask) is True
    assert len(asks) == 3


async def test_a_condition_that_never_holds_is_answered_false_at_the_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time_testing, "WAIT_TIMEOUT_S", 0.05)
    assert await condition_holds_within_bound(lambda: False) is False


async def test_poll_until_returns_once_the_predicate_holds() -> None:
    flag = asyncio.Event()
    asyncio.get_running_loop().call_soon(flag.set)
    await poll_until(flag.is_set)


async def test_poll_until_raises_when_the_bound_passes_first(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time_testing, "WAIT_TIMEOUT_S", 0.05)
    with pytest.raises(AssertionError, match=r"^condition not met within 0\.05s$"):
        await poll_until(lambda: False)


async def test_wait_reached_returns_once_the_event_is_set() -> None:
    reached = asyncio.Event()
    asyncio.get_running_loop().call_soon(reached.set)
    await wait_reached(reached, "the stand-in's park")


async def test_wait_reached_raises_naming_what_was_never_reached_when_the_bound_passes_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(time_testing, "WAIT_TIMEOUT_S", 0.05)
    with pytest.raises(AssertionError, match=r"^the stand-in's park was never reached within 0\.05s$"):
        await wait_reached(asyncio.Event(), "the stand-in's park")


def test_poll_until_blocking_returns_once_another_thread_makes_the_predicate_hold() -> None:
    flag = threading.Event()
    setter = threading.Thread(target=flag.set)
    setter.start()
    poll_until_blocking(flag.is_set)
    setter.join(time_testing.WAIT_TIMEOUT_S)


def test_poll_until_blocking_raises_when_the_bound_passes_first(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time_testing, "WAIT_TIMEOUT_S", 0.05)
    with pytest.raises(AssertionError, match=r"^condition not met within 0\.05s$"):
        poll_until_blocking(lambda: False)


def test_the_virtual_clock_jumps_to_each_timer_and_takes_no_host_time() -> None:
    seen: list[float] = []

    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        assert isinstance(loop, VirtualClockEventLoop)
        seen.append(loop.time())
        # An hour lived on the host would run past the suite's per-test timeout.
        await asyncio.sleep(3600)
        seen.append(loop.time())
        await asyncio.sleep(0.25)
        seen.append(loop.time())

    run_on_virtual_clock(scenario)

    assert seen == [0.0, 3600.0, 3600.25]


def test_the_virtual_clock_serves_ready_work_before_it_jumps() -> None:
    order: list[str] = []

    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        loop.call_later(1, order.append, "timer")
        loop.call_soon(order.append, "ready")
        await asyncio.sleep(2)

    run_on_virtual_clock(scenario)

    assert order == ["ready", "timer"]


def test_in_virtual_time_puts_the_time_module_s_clocks_on_the_loop_and_restores_them() -> None:
    host_time, host_monotonic = time.time, time.monotonic
    seen: dict[str, float] = {}

    @in_virtual_time
    async def scenario(offset: float) -> None:
        before = time.time()
        await asyncio.sleep(offset)
        seen["wall"] = time.time() - before
        seen["monotonic"] = time.monotonic()
        seen["loop"] = asyncio.get_running_loop().time()

    scenario(12.5)

    assert seen == {"wall": 12.5, "monotonic": 12.5, "loop": 12.5}
    assert (time.time, time.monotonic) == (host_time, host_monotonic)


def _bounds_in(tmp_path: Path, source: str) -> list[str]:
    (tmp_path / "case.py").write_text(source)
    return literal_host_time_bounds(tmp_path)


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
    assert _bounds_in(tmp_path, source) == ["case.py:2"]


def test_an_elapsed_time_named_first_and_compared_after_is_found(tmp_path: Path) -> None:
    source = "def case(started):\n    elapsed = time.monotonic() - started\n    assert elapsed < 1.0\n"
    assert _bounds_in(tmp_path, source) == ["case.py:3"]


def test_a_deadline_the_test_reads_the_clock_against_is_found(tmp_path: Path) -> None:
    source = (
        "def case(done):\n"
        "    deadline = time.monotonic() + 5\n"
        "    while not done() and time.monotonic() < deadline:\n"
        "        time.sleep(0.01)\n"
    )
    assert _bounds_in(tmp_path, source) == ["case.py:2"]


@pytest.mark.parametrize(
    "line",
    [
        "future.result(WAIT_TIMEOUT_S)",
        "event.wait(0)",
        "event.wait()",
        "', '.join(names)",
        "process.communicate(b'input')",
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
    assert _bounds_in(tmp_path, source) == []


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
    assert _bounds_in(tmp_path, source) == ["case.py:12", "case.py:13"]


def test_the_sites_name_each_file_under_the_root_and_its_line(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "first.py").write_text("def a(f):\n    f.result(1)\n")
    (tmp_path / "second.py").write_text("\n\ndef b(t):\n    t.join(1)\n")
    assert literal_host_time_bounds(tmp_path) == ["pkg/first.py:2", "second.py:4"]
