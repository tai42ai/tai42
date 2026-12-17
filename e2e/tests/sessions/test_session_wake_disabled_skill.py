"""A wake that builds again reads the build's sources again: a skill's pinned file an administrator disabled since
refuses the build.

Over ``ownership_stack`` (access control on), a person's template of the fake kind names a folder of theirs holding
one stored file in ``skills``, its first build scripted to raise: the open fails before its first build completed, so
a build is due. The stack's root administrator disables the file through the ownership door, and the next input's
wake fails the session ``build_refused`` with the one check's text.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.session_driving import event, person, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.team_things import act_on_team_thing

pytestmark = pytest.mark.needs(
    "kind:identity",
    "kind:versioning",
    "setting:seeded-access-control",
    "setting:agent-kind:e2e-fake-kind",
)

#: The key the stored files' kind is registered under.
_FILES_KIND_KEY = "files"


async def test_a_wake_over_a_skill_file_disabled_since_the_open_fails_build_refused(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    api = person(stack, uniq)
    source = uniq("skill-source").replace("_", "-")
    skill_file = f"{source}/SKILL.md"
    await api.post("/api/storage/resources", json={"id": skill_file, "content_text": "Answer in one line."})
    script = {"fail_at": "build", "fail_calls": [1], "fail_text": "the build broke"}
    agent = await template(api, uniq, skills=[{"name": "one-line", "source": source}], kind_settings=script)
    session_id = (await api.post("/api/sessions", json={"agent": agent}))["id"]
    failed_open = await event(api, session_id, "session.failed")
    assert failed_open["data"] == {"code": "open_failed", "message": "the build broke"}, failed_open

    await act_on_team_thing(stack.api(), _FILES_KIND_KEY, skill_file, "disable")
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "wake"})

    failed = await event(api, session_id, "session.failed", count=2)
    assert failed["data"] == {"code": "build_refused", "message": f"file {skill_file} is disabled"}, failed
