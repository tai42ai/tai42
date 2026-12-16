"""No test waits with no bound, bounds a wait or a duration on the host clock with a number written out, or waits in a
form that returns silently at the one bound.

A wait for something the test caused polls to ``WAIT_TIMEOUT_S`` (``poll_until``, ``poll_until_blocking``,
``wait_reached``); a stand-in's park is named (``park_until``, ``park_until_blocking``, ``park_until_first_done``);
a verdict on a duration the product keeps runs on the virtual clock.

Each file is its own case: the check over the whole tree outgrows one test's timeout, and per file it spreads over
the workers.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from tai42_kit.host_time_check import host_time_break_lines

_TESTS = Path(__file__).parent.parent


@pytest.mark.parametrize("path", sorted(_TESTS.rglob("*.py")), ids=lambda path: path.relative_to(_TESTS).as_posix())
def test_no_test_breaks_the_host_time_rule(path: Path):
    assert host_time_break_lines(path) == []
