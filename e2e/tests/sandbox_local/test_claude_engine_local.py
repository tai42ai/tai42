"""The Claude Code engine brought up over the ``sandbox-local`` provider, with no turn run and so no model called.

The engine runs with the ``python3`` of the session's prepared environment, which adds the template's ``pip`` packages
to those of this environment, the pinned SDK among them. The session's owner holds a connection of their own, its key
of any value.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from tai42_e2e.connections import start_connect
from tai42_e2e.manifests import CLAUDE_CODE
from tai42_e2e.session_log import event
from tai42_e2e.session_setup import close, person, template
from tai42_e2e.stack import TaiStack

#: How long the open is waited for: the install from the package index and the engine's start among it.
_OPEN_DEADLINE = 180.0

# The set's hosts make a session's namespaces on the default backend leg alone.
pytestmark = [
    pytest.mark.backendless,
    pytest.mark.timeout(300),
    pytest.mark.needs(
        "kind:versioning",
        "kind:sandbox:local",
        "setting:agent-kind:claude_code",
        "setting:host-claude-agent-sdk",
    ),
]


async def test_a_template_with_a_pip_package_has_its_engine_up_from_the_open(
    sandbox_local_claude_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    """A session that keeps its engine running opens once the engine's ``hello`` names the pinned SDK."""
    stack = sandbox_local_claude_stack
    api = person(stack, uniq)
    await start_connect(api, CLAUDE_CODE, way="api_key", fields={"anthropic_api_key": uniq("key")})
    packages = {"pip": ["wheel"]}
    agent = await template(api, uniq, kind=CLAUDE_CODE, environment={"packages": packages}, keep_running=True)
    session_id = str((await api.post("/api/sessions", json={"agent": agent}))["id"])
    await event(api, session_id, "session.opened", deadline=_OPEN_DEADLINE)
    environments = Path(stack.config.env["SANDBOX_LOCAL_ROOT"], ".tai-env")
    assert len(list(environments.glob("*/venv/bin/wheel"))) == 1
    await close(api, session_id)
