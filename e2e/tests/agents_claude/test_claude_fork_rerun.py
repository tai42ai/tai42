"""A fork of a ``claude_code`` session run again: its holder lost while the copy was carried, the source's next
holder runs the kind's fork once more, and the new home keeps one conversation, the one carried last."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from tai42_e2e.engine_home_files import kept_conversation, transcripts
from tai42_e2e.holding_worker import TAKE_OVER_DEADLINE, lose_the_holder
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.restarts import deployment_settings
from tai42_e2e.session_log import event, event_names
from tai42_e2e.session_setup import close
from tai42_e2e.stack import TaiStack
from tai42_e2e_waiting import wait_for_async

from ._claude_conversation import SHORT_LEASES, conversing, long_reply
from ._claude_home import conversation, copied
from ._claude_support import SCRIPTED_LEG, engine_home

# The stack runs no backend, so the module is ``backendless``.
pytestmark = [
    pytest.mark.backendless,
    pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files", "process:restart", "mutable"),
    SCRIPTED_LEG,
]


async def _carrying(home: Path) -> Path:
    """The transcript a fork is carrying into the engine's ``home``, once its first piece is there and before the
    copy's id is kept."""

    async def part_way() -> Path | None:
        found = transcripts(home)
        return found[0] if found and kept_conversation(home) is None else None

    return await wait_for_async(part_way, deadline=60, interval=0.05, message=f"no copy was carried into {home}")


@pytest.mark.timeout(300)
async def test_a_fork_run_again_after_its_holder_was_lost_leaves_one_conversation_the_one_carried_last(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    with deployment_settings(stack, SHORT_LEASES):
        api, source = await conversing(stack, uniq)
        await long_reply(api, llm_stub, stack, source, "one")
        fork = str((await api.post(f"/api/sessions/{source}/fork", json={}))["id"])
        home = engine_home(stack, fork)
        first = await _carrying(home)
        await lose_the_holder(stack, source)

        await event(api, fork, "session.opened", deadline=TAKE_OVER_DEADLINE)
        assert (await event_names(api, fork)).count("session.opened") == 1
        assert (await event_names(api, source)).count("session.forked") == 1
        copy_id = kept_conversation(home)
        assert copy_id is not None
        (kept,) = transcripts(home)
        assert (kept.stem, kept != first) == (copy_id, True)
        assert copied(stack, fork) == conversation(engine_home(stack, source))
        await close(api, fork)
        await close(api, source)
