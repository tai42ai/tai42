"""Harness self-test: the sessions stack ends an ask by its expiry within a session's wait.

A session's ask is ended by its expiry only at a pass of the interactions reaper. The stack's interactions settings,
read from its env, pass within half a session's wait, the other half left to the ask's own expiry and its turn.
"""

from __future__ import annotations

import pytest
from tai42_skeleton.interactions.settings import InteractionsSettings

from tai42_e2e.manifests import build_sessions_stack
from tai42_e2e.session_deadline import SESSION_DEADLINE
from tai42_e2e.settings import HarnessSettings
from tai42_e2e.variants import resolve_variants

from ._resources_support import UNSERVED_BROKER_URL, never_booted_resources

pytestmark = pytest.mark.needs("no-stack")


def test_the_sessions_stack_s_reaper_passes_within_half_a_session_s_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    resources = never_booted_resources(
        connectors_kek="k", connectors_state_hmac_key="h", broker_url=UNSERVED_BROKER_URL
    )
    env = build_sessions_stack(resources, resolve_variants(HarnessSettings())).env
    for name, value in env.items():
        if name.startswith("INTERACTIONS_"):
            monkeypatch.setenv(name, value)

    settings = InteractionsSettings()

    assert settings.expiry_reaper_interval_seconds <= SESSION_DEADLINE / 2
