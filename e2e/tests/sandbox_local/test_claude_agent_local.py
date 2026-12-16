"""The real Claude Code engine over the ``sandbox-local`` provider.

The provider runs the session on the host in namespaces of its own, its disks mounted at ``/workspace`` and at the
kind's home. The engine runs with the ``python3`` the provider's ``PATH`` setting names: the one of this environment,
where the pinned SDK and the Claude Code it bundles are installed, read on the host. On a template that names ``pip``
packages it is the one of the prepared environment, layered on this environment's. The session's owner holds no
connection, so its turn runs on the deployment's credential, the Anthropic key.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from tai42_e2e.manifests import CLAUDE_CODE
from tai42_e2e.real_claude_code import (
    ANTHROPIC_LEG,
    REAL_TURN_DEADLINE,
    anthropic_model,
    anthropic_session,
    assert_the_pinned_engine_answered,
)
from tai42_e2e.session_driving import close, event, events, input_reply, person, template
from tai42_e2e.stack import TaiStack

pytestmark = [
    *ANTHROPIC_LEG,
    pytest.mark.needs(
        "kind:versioning",
        "kind:sandbox:local",
        "setting:agent-kind:claude_code",
        "setting:real-credentials",
        "setting:host-claude-agent-sdk",
    ),
]


async def test_a_turn_answers_on_the_pinned_engine_run_on_the_host(
    sandbox_local_claude_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sandbox_local_claude_stack, uniq)
    session_id = await anthropic_session(api, uniq)
    token = uniq("ack")
    reply = await input_reply(
        api, session_id, f"Reply with exactly this word and nothing else: {token}", deadline=REAL_TURN_DEADLINE
    )
    assert token in reply
    logged = await events(api, session_id)
    assert_the_pinned_engine_answered(logged)
    (usage,) = [frame for frame in logged if frame["event"] == "usage"]
    assert usage["turn"] == 1
    assert usage["data"]["input_tokens"] > 0
    assert usage["data"]["output_tokens"] > 0
    assert usage["data"]["cost_usd"] > 0
    await close(api, session_id)


async def test_a_template_with_a_pip_package_has_its_engine_up_from_the_open(
    sandbox_local_claude_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    """No turn runs, so no model is called: a session that keeps its engine running opens once the engine's ``hello``
    names the pinned SDK."""
    stack = sandbox_local_claude_stack
    api = person(stack, uniq)
    agent = await template(
        api,
        uniq,
        kind=CLAUDE_CODE,
        kind_settings={"model": anthropic_model()},
        environment={"packages": {"pip": ["wheel"]}},
        keep_running=True,
    )
    session_id = str((await api.post("/api/sessions", json={"agent": agent}))["id"])
    await event(api, session_id, "session.opened", deadline=REAL_TURN_DEADLINE)
    environments = Path(stack.config.env["SANDBOX_LOCAL_ROOT"], ".tai-env")
    assert len(list(environments.glob("*/venv/bin/wheel"))) == 1
    await close(api, session_id)
