"""The engine's life around a rewind of a ``claude_code`` session: the engine kept running ends its Claude Code for
the act and stays up after it, one not kept running is brought up for the act and down after it with no failure, and
neither needs a credential for the act."""

from __future__ import annotations

import os
from collections.abc import Callable

import pytest

from tai42_e2e.connections import disconnect_all
from tai42_e2e.engine_home_files import engine_lives
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.session_deadline import SESSION_DEADLINE
from tai42_e2e.session_log import event_names, events_named
from tai42_e2e.session_rows import state
from tai42_e2e.session_setup import close
from tai42_e2e.stack import TaiStack
from tai42_e2e_waiting import wait_for

from ._claude_conversation import CHECKPOINTS, NOTES, WRITES, conversing, rewound, wrote
from ._claude_support import CLAUDE_CODE, SCRIPTED_LEG, claude_code_running, engine_home, session_workspace

# The stack runs no backend, so the module is ``backendless``.
pytestmark = [
    pytest.mark.backendless,
    pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files"),
    SCRIPTED_LEG,
]


def _runs(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.mark.parametrize("keep_running", [True, False])
async def test_a_rewind_ends_the_running_claude_code_and_leaves_the_engine_as_the_session_keeps_it(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str], keep_running: bool
) -> None:
    stack = claude_agent_stack
    api, session_id = await conversing(stack, uniq, kind_settings={**WRITES, **CHECKPOINTS}, keep_running=keep_running)
    await wrote(api, llm_stub, stack, session_id, "one", "two")
    home = engine_home(stack, session_id)
    running = claude_code_running(stack, session_id, 1 if keep_running else 0)
    await disconnect_all(api, CLAUDE_CODE, (await api.get(f"/api/sessions/{session_id}"))["owner"])

    assert await rewound(api, session_id, 2) is True
    await state(api, session_id, "idle")
    assert (session_workspace(stack, session_id) / NOTES).read_text(encoding="utf-8") == "one"
    assert not any(_runs(pid) for pid in running)
    wait_for(
        lambda: engine_lives(home) == keep_running,
        deadline=SESSION_DEADLINE,
        message=f"the engine of {home} was not left as kept",
    )
    assert "kind.shutdown_failed" not in await event_names(api, session_id)
    assert [frame["data"]["code"] for frame in await events_named(api, session_id, "error")] == []
    await close(api, session_id)
