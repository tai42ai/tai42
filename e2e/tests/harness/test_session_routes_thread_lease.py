"""Harness self-test: the session-routes stack lets a lost delivering worker's thread lease lapse within a take-over.

A route's message a session took holds its thread's lease to the end of the session's turn; where its worker is lost,
the thread's next message waits for that lease to lapse. The stack's conversations settings, read from its env, lapse
it within half the take-over wait, the other half left to the respawn and the next turn.
"""

from __future__ import annotations

import pytest
from tai42_skeleton.conversations.settings import ConversationsSettings

from tai42_e2e.manifests import build_session_routes_stack
from tai42_e2e.session_driving import TAKE_OVER_DEADLINE
from tai42_e2e.settings import HarnessSettings
from tai42_e2e.variants import resolve_variants

from ._resources_support import UNSERVED_BROKER_URL, never_booted_resources

pytestmark = pytest.mark.needs("no-stack")


def test_a_lost_delivering_worker_s_thread_lease_lapses_within_half_the_take_over_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resources = never_booted_resources(
        connectors_kek="k", connectors_state_hmac_key="h", broker_url=UNSERVED_BROKER_URL
    )
    env = build_session_routes_stack(resources, resolve_variants(HarnessSettings())).env
    for name, value in env.items():
        if name.startswith("CONVERSATIONS_"):
            monkeypatch.setenv(name, value)

    settings = ConversationsSettings()

    assert settings.thread_lease_seconds <= TAKE_OVER_DEADLINE / 2
