"""No test waits with no bound, bounds a wait or a duration on the host clock with a number written out, or waits in a
form that returns silently at the one bound.

A wait for something the test caused polls to ``WAIT_TIMEOUT_S`` (``poll_until``, ``poll_until_blocking``,
``wait_reached``); a stand-in's park is named (``park_until``, ``park_until_blocking``, ``park_until_first_done``);
a verdict on a duration the product keeps runs on the virtual clock.
"""

from __future__ import annotations

from pathlib import Path

from tai42_kit.time_testing import host_time_breaks

_TESTS = Path(__file__).parent.parent


def test_no_test_breaks_the_host_time_rule():
    assert host_time_breaks(_TESTS) == []
