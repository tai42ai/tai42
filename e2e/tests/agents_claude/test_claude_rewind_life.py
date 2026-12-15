"""The engine's life around a rewind of a ``claude_code`` session: the engine kept running ends its Claude Code before
the act and stays up after it, one not kept running is brought up for the act and down after it with no failure, and
neither is sent credentials for the act; and the rewind's relay ended at its own bound before the answer, the rewind
asked again on the next relay and made once."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.engine_home_files import engine_lives
from tai42_e2e.session_driving import SESSION_DEADLINE, close, event_names, state
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async
from tai42_e2e_fixtures.scripted_engine.conversing_views import acts_named

from ._claude_conversation import CHECKPOINTS, conversing, credentials_read, rewound, said
from ._claude_support import engine_home

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files")


@pytest.mark.parametrize(
    ("keep_running", "acts"),
    [
        (True, ["disconnect", "connect", "rewind_files", "disconnect"]),
        (False, ["connect", "rewind_files", "disconnect"]),
    ],
)
async def test_a_rewind_ends_the_running_claude_code_first_and_leaves_the_engine_as_the_session_keeps_it(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str], keep_running: bool, acts: list[str]
) -> None:
    stack = claude_agent_stack
    api, session_id = await conversing(stack, uniq, kind_settings=CHECKPOINTS, keep_running=keep_running)
    await said(api, session_id, "one", "two")
    home = engine_home(stack, session_id)
    acted = len(acts_named(home))
    read = credentials_read(home)
    assert read != []
    assert await rewound(api, session_id, 2) is True
    await state(api, session_id, "idle")
    assert acts_named(home)[acted:] == acts
    assert credentials_read(home) == read

    async def left_as_kept() -> bool:
        return engine_lives(home) == keep_running

    await wait_for_async(left_as_kept, deadline=SESSION_DEADLINE, message=f"the engine of {home} was not left as kept")
    assert "kind.shutdown_failed" not in await event_names(api, session_id)
    await close(api, session_id)


async def test_a_rewind_answered_after_its_relay_ended_at_its_bound_is_made_once(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api, session_id = await conversing(
        stack, uniq, "answers_a_rewind_past_its_relays_bound.py", kind_settings=CHECKPOINTS, keep_running=True
    )
    await said(api, session_id, "one")
    assert await rewound(api, session_id, 1) is True
    assert acts_named(engine_home(stack, session_id)).count("rewind_files") == 1
    assert (await event_names(api, session_id)).count("session.rewound") == 1
    await close(api, session_id)
