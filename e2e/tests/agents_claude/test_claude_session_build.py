"""The files a template of the ``claude_code`` kind puts into a session: its instructions, skills and slash commands in
the workspace and its plugins on the home; what a version move removes of them, a person's own files kept; and a
build stopped part-way, run again."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from tai42_e2e.session_driving import close, event, file_put, opened, session_file, state, template
from tai42_e2e.stack import TaiStack
from tai42_e2e_fixtures.sandbox_disks import ROOT_SETTING, workspace_disk

from ._claude_support import CLAUDE_CODE, engine_home, signed_in, stored_folder

pytestmark = pytest.mark.needs("kind:versioning", "kind:storage", "setting:agent-kind:claude_code", "files")


def _tree(directory: Path) -> dict[str, str]:
    """The text of each file under ``directory``, by its path there."""
    return {
        str(path.relative_to(directory)): path.read_text(encoding="utf-8")
        for path in directory.rglob("*")
        if path.is_file()
    }


async def test_a_session_with_the_default_instructions_holds_their_first_two_lines_in_its_claude_md(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = await signed_in(claude_agent_stack, uniq)
    defaults = (await api.get("/api/agent-defaults"))["instructions"]
    session_id = await opened(api, await template(api, uniq, kind=CLAUDE_CODE, instructions=defaults))
    written = (await session_file(api, session_id, "CLAUDE.md")).decode()
    assert written.splitlines()[:2] == [
        "Never write a secret into the workspace: what you were given to sign in with is in your environment and your "
        "home, and nowhere else.",
        "When you need to know how this platform works — its tools, routes, settings or concepts — use its docs tools "
        "before guessing.",
    ]
    await close(api, session_id)


async def test_a_version_move_removes_what_the_version_dropped_and_keeps_a_person_s_files(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api = await signed_in(stack, uniq)
    both = {"SKILL.md": "Write notes.", "parts/long.md": "Long notes."}
    agent = await template(
        api,
        uniq,
        kind=CLAUDE_CODE,
        instructions="v1",
        skills=[
            {"name": "notes", "source": await stored_folder(api, uniq, both)},
            {"name": "visited", "source": await stored_folder(api, uniq, both)},
            {"name": "dropped", "source": await stored_folder(api, uniq, both)},
        ],
        kind_folders=[
            {"name": "kept", "source": await stored_folder(api, uniq, {"plugin.json": "{}", "hooks/on.json": "{}"})},
            {"name": "gone", "source": await stored_folder(api, uniq, {"plugin.json": "{}"})},
        ],
        kind_settings={"slash_commands": {"tidy": "Tidy up.", "sweep": "Sweep up."}},
    )
    session_id = await opened(api, agent)
    claude = Path(workspace_disk(stack.config.env[ROOT_SETTING], session_id), ".claude")
    plugins = engine_home(stack, session_id) / "plugins"
    assert await session_file(api, session_id, "CLAUDE.md") == b"v1"
    assert _tree(claude) == {
        **{f"skills/{name}/{path}": text for name in ("notes", "visited", "dropped") for path, text in both.items()},
        "commands/tidy.md": "Tidy up.",
        "commands/sweep.md": "Sweep up.",
    }
    assert _tree(plugins) == {"kept/plugin.json": "{}", "kept/hooks/on.json": "{}", "gone/plugin.json": "{}"}

    persons = {
        "skills/notes/mine.md": "Mine, in a kept skill.",
        "skills/visited/mine.md": "Mine, in a dropped skill.",
        "skills/own/SKILL.md": "My own skill.",
        "commands/mine.md": "My own command.",
    }
    for path, text in persons.items():
        await file_put(api, session_id, f".claude/{path}", text.encode())
    moved = {
        "kind": CLAUDE_CODE,
        "instructions": "v2",
        "skills": [{"name": "notes", "source": await stored_folder(api, uniq, {"SKILL.md": "Write short notes."})}],
        "kind_folders": [{"name": "kept", "source": await stored_folder(api, uniq, {"plugin.json": '{"v": 2}'})}],
        "kind_settings": {"slash_commands": {"tidy": "Tidy up well."}},
    }
    await api.post(f"/api/agents/{agent}/versions", json=moved)
    await api.post(f"/api/sessions/{session_id}/agent-version", json={})
    await event(api, session_id, "session.agent_version")

    assert await session_file(api, session_id, "CLAUDE.md") == b"v2"
    assert _tree(claude) == {
        "skills/notes/SKILL.md": "Write short notes.",
        "commands/tidy.md": "Tidy up well.",
        **persons,
    }
    assert _tree(plugins) == {"kept/plugin.json": '{"v": 2}'}
    emptied = ["skills/notes/parts", "skills/visited/parts", "skills/dropped"]
    assert [path for path in emptied if (claude / path).exists()] == []
    assert [path for path in ("kept/hooks", "gone") if (plugins / path).exists()] == []
    await close(api, session_id)


async def test_a_build_stopped_after_its_removals_leaves_run_again_what_one_run_leaves(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api = await signed_in(stack, uniq)
    agent = await template(
        api,
        uniq,
        kind=CLAUDE_CODE,
        instructions="v1",
        skills=[{"name": "dropped", "source": await stored_folder(api, uniq, {"SKILL.md": "Write notes."})}],
        kind_settings={"slash_commands": {"sweep": "Sweep up."}},
    )
    session_id = await opened(api, agent)
    claude = Path(workspace_disk(stack.config.env[ROOT_SETTING], session_id), ".claude")
    await file_put(api, session_id, ".claude/skills/fresh", b"in the way")
    moved = {
        "kind": CLAUDE_CODE,
        "instructions": "v2",
        "skills": [{"name": "fresh", "source": await stored_folder(api, uniq, {"SKILL.md": "Write short notes."})}],
        "kind_settings": {"slash_commands": {"tidy": "Tidy up."}},
    }
    await api.post(f"/api/agents/{agent}/versions", json=moved)
    await api.post(f"/api/sessions/{session_id}/agent-version", json={})
    failed = await event(api, session_id, "session.failed")
    assert failed["data"]["code"] == "wake_failed"
    await state(api, session_id, "failed", compute="none")
    assert _tree(claude) == {"skills/fresh": "in the way"}

    (claude / "skills" / "fresh").unlink()
    await api.post(f"/api/sessions/{session_id}/agent-version", json={"version": 2})
    await event(api, session_id, "session.agent_version")
    assert await session_file(api, session_id, "CLAUDE.md") == b"v2"
    assert _tree(claude) == {"skills/fresh/SKILL.md": "Write short notes.", "commands/tidy.md": "Tidy up."}
    assert not (claude / "skills" / "dropped").exists()
    await close(api, session_id)
