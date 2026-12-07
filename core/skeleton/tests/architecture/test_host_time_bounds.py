"""No test bounds a wait or a duration on the host clock with a number written out.

A wait for something the test caused takes ``WAIT_TIMEOUT_S``; a verdict on a duration the product
keeps runs on the virtual clock.
"""

from __future__ import annotations

from pathlib import Path

from tai42_kit.time_testing import literal_host_time_bounds

_TESTS = Path(__file__).parent.parent


def test_no_test_bounds_a_wait_or_a_duration_on_the_host_clock_with_a_number_written_out():
    assert literal_host_time_bounds(_TESTS) == []
