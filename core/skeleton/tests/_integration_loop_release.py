"""The release of the kit resources a test's event loop opened, which every ``integration`` test takes.

An unreleased pool's connections outlive the test, and a real-backend session exhausts the server's
connections.
"""

from __future__ import annotations

import pytest
from tai42_kit.loop_bound_testing import loop_resources_released

__all__ = ["integration_test_releases_its_loop", "loop_resources_released"]


@pytest.fixture(autouse=True)
def integration_test_releases_its_loop(request: pytest.FixtureRequest) -> None:
    """Give every ``integration`` test ``loop_resources_released``.

    Requested from an autouse fixture, it is set up before the test's own fixtures, so its release
    runs after their teardown, which may lease a client of its own."""
    if request.node.get_closest_marker("integration") is not None:
        request.getfixturevalue("loop_resources_released")
