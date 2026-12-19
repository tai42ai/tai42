"""A session's wake builds again only while a build is due, and a build reads its sources again: a skill's pinned file
an administrator disabled since the open refuses a due build and is not read by a wake with no build due.

A person's template of the fake kind names a folder of theirs holding one stored file in ``skills``, and the stack's
root administrator disables the file through the ownership door before the next input:

- over ``ownership_stack`` (access control on), the template's first build is scripted to raise, so the open fails
  before its first build completed and a build is due: the input's wake fails the session ``build_refused`` with the
  one check's text;
- over ``ownership_idle_stack`` (access control on, an idle session asleep within seconds), the session opens and
  sleeps: the input wakes it and runs its turn over the workspace it built, the session never ``failed``.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.manifests.sessions import SESSIONS_CLOCK_IDLE_SECONDS
from tai42_e2e.session_log import event, event_names, input_reply
from tai42_e2e.session_setup import opened, person, template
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


async def _stored_skill_source(api: ApiClient, uniq: Callable[[str], str]) -> tuple[str, str]:
    """A folder of the person's holding one stored skill file; the folder and the file's id."""
    source = uniq("skill-source").replace("_", "-")
    skill_file = f"{source}/SKILL.md"
    await api.post("/api/storage/resources", json={"id": skill_file, "content_text": "Answer in one line."})
    return source, skill_file


async def test_a_wake_over_a_skill_file_disabled_since_the_open_fails_build_refused(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    api = person(stack, uniq)
    source, skill_file = await _stored_skill_source(api, uniq)
    script = {"fail_at": "build", "fail_calls": [1], "fail_text": "the build broke"}
    agent = await template(api, uniq, skills=[{"name": "one-line", "source": source}], kind_settings=script)
    session_id = (await api.post("/api/sessions", json={"agent": agent}))["id"]
    failed_open = await event(api, session_id, "session.failed")
    assert failed_open["data"] == {"code": "open_failed", "message": "the build broke"}, failed_open

    await act_on_team_thing(stack.api(), _FILES_KIND_KEY, skill_file, "disable")
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "wake"})

    failed = await event(api, session_id, "session.failed", count=2)
    assert failed["data"] == {"code": "build_refused", "message": f"file {skill_file} is disabled"}, failed


async def test_a_wake_over_a_skill_file_disabled_since_the_open_runs_on_its_built_workspace(
    ownership_idle_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_idle_stack
    api = person(stack, uniq)
    source, skill_file = await _stored_skill_source(api, uniq)
    session_id = await opened(api, await template(api, uniq, skills=[{"name": "one-line", "source": source}]))
    await event(api, session_id, "session.asleep", deadline=_SLEEP_DEADLINE)

    await act_on_team_thing(stack.api(), _FILES_KIND_KEY, skill_file, "disable")
    await input_reply(api, session_id, "wake")

    assert "session.failed" not in await event_names(api, session_id)
