"""The release of the kit resources a test's event loop opened, which every ``integration`` test takes."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
from tai42_kit.loop_bound import release_loop_bound_resources


@pytest.fixture
async def loop_resources_released() -> AsyncIterator[None]:
    """Release the kit resources kept for the test's event loop at teardown.

    Each test runs on its own event loop and the kit pools its clients per loop, so an unreleased
    pool's connections outlive the test and a real-backend session exhausts the server's
    connections."""
    yield
    await release_loop_bound_resources()


@pytest.fixture(autouse=True)
def integration_test_releases_its_loop(request: pytest.FixtureRequest) -> None:
    """Give every ``integration`` test ``loop_resources_released``.

    Requested from an autouse fixture, it is set up before the test's own fixtures, so its release
    runs after their teardown, which may lease a client of its own."""
    if request.node.get_closest_marker("integration") is not None:
        request.getfixturevalue("loop_resources_released")
