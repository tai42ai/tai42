"""The ``claude_code`` sets' stack as a case changes it."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from tai42_e2e.manifests.sessions import SESSIONS_FAST_WALK_SECONDS, SESSIONS_SHORT_LEASE_SECONDS
from tai42_e2e.restarts import deployment_settings
from tai42_e2e.stack import TaiStack


@pytest.fixture
def takeover_stack(claude_agent_stack: TaiStack) -> Iterator[TaiStack]:
    """The set's stack whose holders' leases lapse and are taken over by the walk within seconds."""
    settings = {
        "TAI_SESSIONS_LEASE_SECONDS": str(SESSIONS_SHORT_LEASE_SECONDS),
        "TAI_SESSIONS_REAP_INTERVAL_SECONDS": str(SESSIONS_FAST_WALK_SECONDS),
    }
    with deployment_settings(claude_agent_stack, settings):
        yield claude_agent_stack
