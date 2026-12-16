"""The ``claude_code`` sets' stack as a case changes it."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from tai42_e2e.llmstub import LlmStub
from tai42_e2e.manifests.sessions import SESSIONS_FAST_WALK_SECONDS, SESSIONS_SHORT_LEASE_SECONDS
from tai42_e2e.restarts import deployment_settings
from tai42_e2e.stack import TaiStack

#: How long an ask whose raiser names no expiry waits on ``short_ask_stack``.
ASK_EXPIRY_SECONDS = 2


@pytest.fixture(autouse=True)
def _model_script_cleared(llm_stub: LlmStub) -> None:
    """Each case scripts its own model replies: the stub's script, its record and its hold are cleared before it."""
    llm_stub.reset()


@pytest.fixture
def takeover_stack(claude_agent_stack: TaiStack) -> Iterator[TaiStack]:
    """The set's stack whose holders' leases lapse and are taken over by the walk within seconds."""
    settings = {
        "TAI_SESSIONS_LEASE_SECONDS": str(SESSIONS_SHORT_LEASE_SECONDS),
        "TAI_SESSIONS_REAP_INTERVAL_SECONDS": str(SESSIONS_FAST_WALK_SECONDS),
    }
    with deployment_settings(claude_agent_stack, settings):
        yield claude_agent_stack


@pytest.fixture
def short_ask_stack(claude_agent_stack: TaiStack) -> Iterator[TaiStack]:
    """The set's stack whose asks expire ``ASK_EXPIRY_SECONDS`` after their raise."""
    with deployment_settings(claude_agent_stack, {"TAI_SESSIONS_ASK_EXPIRY_SECONDS": str(ASK_EXPIRY_SECONDS)}):
        yield claude_agent_stack
