"""The files a template of the ``claude_code`` kind puts into a session: its instructions, skills and slash commands in
the workspace and its plugins on the home; and what a version move removes of them, a person's own files kept."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.session_driving import close, event, file_put, opened, session_file, template
from tai42_e2e.stack import TaiStack
from tai42_e2e_fixtures.sandbox_disks import ROOT_SETTING, workspace_disk

from ._claude_support import CLAUDE_CODE, engine_home, signed_in

pytestmark = pytest.mark.needs("kind:versioning", "kind:storage", "setting:agent-kind:claude_code", "files")


async def _stored_folder(api: ApiClient, uniq: Callable[[str], str], files: dict[str, str]) -> str:
    """A stored folder holding ``files``, the text of each by its path; its source."""
    source = uniq("folder").replace("_", "-")
    for path, text in files.items():
        await api.post("/api/storage/resources", json={"id": f"{source}/{path}", "content_text": text})
    return source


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
            {"name": "notes", "source": await _stored_folder(api, uniq, both)},
            {"name": "visited", "source": await _stored_folder(api, uniq, both)},
            {"name": "dropped", "source": await _stored_folder(api, uniq, both)},
        ],
        kind_folders=[
            {"name": "kept", "source": await _stored_folder(api, uniq, {"plugin.json": "{}", "hooks/on.json": "{}"})},
            {"name": "gone", "source": await _stored_folder(api, uniq, {"plugin.json": "{}"})},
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
        "skills": [{"name": "notes", "source": await _stored_folder(api, uniq, {"SKILL.md": "Write short notes."})}],
        "kind_folders": [{"name": "kept", "source": await _stored_folder(api, uniq, {"plugin.json": '{"v": 2}'})}],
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
