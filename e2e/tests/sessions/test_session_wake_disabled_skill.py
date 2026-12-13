"""A sleeping session's wake builds again over its sources: a skill's pinned file an administrator disabled since
refuses the build.

Over ``ownership_idle_stack`` (access control on, an idle session asleep within seconds), a person's template of the
fake kind names a folder of theirs holding one stored file in ``skills``; the session opens and sleeps, the stack's
root administrator disables the file through the ownership door, and the next input's wake fails the session
``build_refused`` with the one check's text.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.manifests.sessions import SESSIONS_CLOCK_IDLE_SECONDS
from tai42_e2e.session_driving import event, opened, person, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.team_things import act_on_team_thing

pytestmark = pytest.mark.needs(
    "kind:identity",
    "kind:versioning",
    "setting:seeded-access-control",
    "setting:agent-kind:e2e-fake-kind",
)

#: How long the walk's sleep of an idle session is waited for.
_SLEEP_DEADLINE = SESSIONS_CLOCK_IDLE_SECONDS + 15.0

#: The key the stored files' kind is registered under.
_FILES_KIND_KEY = "files"


async def test_a_wake_over_a_skill_file_disabled_since_the_open_fails_build_refused(
    ownership_idle_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_idle_stack
    api = person(stack, uniq)
    source = uniq("skill-source").replace("_", "-")
    skill_file = f"{source}/SKILL.md"
    await api.post("/api/storage/resources", json={"id": skill_file, "content_text": "Answer in one line."})
    session_id = await opened(api, await template(api, uniq, skills=[{"name": "one-line", "source": source}]))
    await event(api, session_id, "session.asleep", deadline=_SLEEP_DEADLINE)

    await act_on_team_thing(stack.api(), _FILES_KIND_KEY, skill_file, "disable")
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "wake"})

    failed = await event(api, session_id, "session.failed")
    assert failed["data"] == {"code": "build_refused", "message": f"file {skill_file} is disabled"}, failed
