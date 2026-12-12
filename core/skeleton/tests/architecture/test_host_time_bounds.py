"""No test waits with no bound, nor bounds a wait or a duration on the host clock with a number written out.

A wait for something the test caused takes ``WAIT_TIMEOUT_S``; a stand-in's park is named ``park_until``; a verdict
on a duration the product keeps runs on the virtual clock.
"""

from __future__ import annotations

from pathlib import Path

from tai42_kit.time_testing import host_time_breaks

_TESTS = Path(__file__).parent.parent


def test_no_test_waits_without_a_bound_or_bounds_time_on_the_host_clock_with_a_number():
    assert host_time_breaks(_TESTS) == []
