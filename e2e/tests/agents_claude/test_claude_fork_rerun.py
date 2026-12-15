"""A fork of a ``claude_code`` session run again: its holder lost while the copy was carried, the source's next
holder runs the kind's fork once more, and the new home keeps one conversation, the one carried last."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from tai42_e2e.manifests.sessions import SESSIONS_FAST_WALK_SECONDS, SESSIONS_SHORT_LEASE_SECONDS
from tai42_e2e.restarts import deployment_settings
from tai42_e2e.session_driving import TAKE_OVER_DEADLINE, close, event, event_names, lose_the_holder
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async

from ._claude_conversation import conversation, conversing, copied, kept_conversation, said, transcripts
from ._claude_support import engine_home

pytestmark = pytest.mark.needs(
    "kind:versioning", "setting:agent-kind:claude_code", "files", "process:restart", "mutable"
)

#: Holders whose leases lapse within seconds, taken over by the walk.
_SHORT_LEASES = {
    "TAI_SESSIONS_LEASE_SECONDS": str(SESSIONS_SHORT_LEASE_SECONDS),
    "TAI_SESSIONS_REAP_INTERVAL_SECONDS": str(SESSIONS_FAST_WALK_SECONDS),
}


async def _carrying(home: Path) -> Path:
    """The transcript a fork is carrying into the engine's ``home``, once its first piece is there and before the
    copy's id is kept."""

    async def part_way() -> Path | None:
        found = transcripts(home)
        return found[0] if found and kept_conversation(home) is None else None

    return await wait_for_async(part_way, deadline=60, interval=0.05, message=f"no copy was carried into {home}")


async def test_a_fork_run_again_after_its_holder_was_lost_leaves_one_conversation_the_one_carried_last(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    with deployment_settings(stack, _SHORT_LEASES):
        api, source = await conversing(stack, uniq, "writes_a_long_reply.py")
        await said(api, source, "one")
        fork = str((await api.post(f"/api/sessions/{source}/fork", json={}))["id"])
        home = engine_home(stack, fork)
        first = await _carrying(home)
        lose_the_holder(stack)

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
