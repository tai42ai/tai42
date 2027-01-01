"""A person's own Claude Code skill, put into their session's workspace through the files door, is used by the real
engine on the next turn: nothing is synced, copied or restarted.

The engine is the real one over the fake sandbox provider. The session's owner holds no connection, so its turn runs on
the deployment's credential, the Anthropic key.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.real_claude_code import ANTHROPIC_LEG, REAL_TURN_DEADLINE, anthropic_session
from tai42_e2e.session_files import file_put
from tai42_e2e.session_log import events, input_reply
from tai42_e2e.session_setup import close, person
from tai42_e2e.stack import TaiStack

# The stack runs no backend, so the module is ``backendless``.
pytestmark = [
    pytest.mark.backendless,
    *ANTHROPIC_LEG,
    pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "setting:real-credentials"),
]


async def test_a_skill_put_into_the_workspace_is_used_on_the_next_turn(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(claude_agent_stack, uniq)
    skill = uniq("passphrase").replace("_", "-")
    # The person allows the skill as their own settings would, so the turn waits on no permission prompt.
    allowed = {"permissions": {"allow": [f"Skill({skill})"]}}
    session_id = await anthropic_session(api, uniq, kind_settings={"settings": allowed})
    # The word stands in the skill's body alone: a reply that holds it read the skill.
    word = uniq("word")
    body = (
        f"---\nname: {skill}\ndescription: Gives the passphrase. Use it when the user asks for the passphrase.\n---\n\n"
        f"The passphrase is {word}. Reply with the passphrase and nothing else.\n"
    )
    await file_put(api, session_id, f".claude/skills/{skill}/SKILL.md", body.encode())
    reply = await input_reply(
        api, session_id, f"Use the {skill} skill to tell me the passphrase.", deadline=REAL_TURN_DEADLINE
    )
    assert word in reply
    logged = await events(api, session_id)
    (call,) = [frame for frame in logged if frame["event"] == "tool.call" and frame["data"]["name"] == "Skill"]
    assert call["turn"] == 1
    assert skill in call["data"]["arguments"].values()
    (result,) = [
        frame
        for frame in logged
        if frame["event"] == "tool.result" and frame["data"]["call_id"] == call["data"]["call_id"]
    ]
    assert result["data"]["ok"] is True
    await close(api, session_id)
