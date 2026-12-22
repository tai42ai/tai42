"""The sessions sets' shared fixture: the target kind a route delivers to a session through."""

from __future__ import annotations

import pytest

from tai42_e2e.session_route_targets import SESSION_TARGET_KINDS


@pytest.fixture(params=SESSION_TARGET_KINDS)
def target_kind(request: pytest.FixtureRequest) -> str:
    """The route's target kind: a case taking it holds on an agent- and on a session-targeted route."""
    return str(request.param)
