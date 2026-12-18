"""A template's skills naming an installed skill by ``item``, over a manifest that lists one installed skill by hand.

The stack's manifest lists ``HAND_LISTED_SKILL`` with no install behind it, so no stored file lies under its folder.
Each principal is an editor-role account acting through a seeded key.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.index_pages import listed_rows
from tai42_e2e.manifests import HAND_LISTED_SKILL
from tai42_e2e.session_driving import person
from tai42_e2e.stack import TaiStack
from tai42_e2e_kinds.names import FAKE_KIND

pytestmark = pytest.mark.needs("kind:versioning", "kind:storage", "setting:agent-kind:e2e-fake-kind")

#: The folder a save resolves for the hand-listed skill: its item's folder at its listed version.
_HAND_LISTED_FOLDER = f".tai42-skills/{HAND_LISTED_SKILL.name}/{HAND_LISTED_SKILL.version}"


def _template(**folders: list[dict[str, Any]]) -> dict[str, Any]:
    return {"kind": FAKE_KIND, "instructions": "Answer in one line.", **folders}


async def test_the_skills_listing_reads_the_manifest_s_installed_skills(
    hand_listed_skill_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(hand_listed_skill_stack, uniq)
    assert await api.get("/api/skills") == [HAND_LISTED_SKILL.model_dump(mode="json")]


async def test_a_hand_listed_skill_s_save_is_refused_with_no_stored_file_under_its_resolved_folder(
    hand_listed_skill_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(hand_listed_skill_stack, uniq)
    name = uniq("tpl")
    body = {**_template(skills=[{"name": "guide", "item": HAND_LISTED_SKILL.name}]), "name": name}
    assert await api.post("/api/agents", json=body, expect=400) == {
        "error": f"skill guide: no stored file under {_HAND_LISTED_FOLDER}",
        "field": "skills",
    }
    assert name not in await listed_rows(api, "/api/agents")


async def test_a_skills_entry_naming_an_installed_skill_is_refused_each_member_the_save_resolves(
    hand_listed_skill_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(hand_listed_skill_stack, uniq)
    item = HAND_LISTED_SKILL.name
    refusals = [
        ({"name": "guide"}, "give exactly one of source or item"),
        (
            {"name": "guide", "item": item, "source": uniq("guides")},
            "source is the platform's for an installed skill; a save resolves it",
        ),
        (
            {"name": "guide", "item": item, "version": HAND_LISTED_SKILL.version},
            "version is the platform's; a save resolves it",
        ),
        ({"name": "guide", "item": "absent-skill"}, "skill absent-skill is not installed"),
    ]
    for entry, refusal in refusals:
        name = uniq("tpl")
        answer = await api.post("/api/agents", json={**_template(skills=[entry]), "name": name}, expect=400)
        assert answer == {"error": f"skill guide: {refusal}", "field": "skills"}
        assert name not in await listed_rows(api, "/api/agents")


async def test_a_kind_folder_carrying_an_installed_skill_s_member_is_refused(
    hand_listed_skill_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(hand_listed_skill_stack, uniq)
    folder = uniq("notes")
    await api.post("/api/storage/resources", json={"id": f"{folder}/a.md", "content_text": "# a note"})
    for member, value in (("item", HAND_LISTED_SKILL.name), ("version", HAND_LISTED_SKILL.version)):
        entry = {"name": "notes", "source": folder, member: value}
        answer = await api.post("/api/agents/validate", json=_template(kind_folders=[entry]), expect=400)
        assert answer == {
            "error": f"kind folder notes: {member} is not taken: a kind folder is a stored folder",
            "field": "kind_folders",
        }
